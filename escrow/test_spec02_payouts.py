"""SPEC-02 : reversements enregistrés comme intentions, exécutés une seule fois, vers le
compte de paiement vérifié du bénéficiaire. Aucun test ne touche le réseau."""

import importlib
import threading
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock
from unittest.mock import patch

import requests
from django.apps import apps as django_apps
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.db import connection
from django.db import IntegrityError
from django.db import transaction
from django.test import override_settings
from django.test import TestCase
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.models import Payout
from escrow.services import payouts
from escrow.services.order_lifecycle import OrderLifecycleError
from escrow.services.order_lifecycle import OrderLifecycleService
from escrow.services.payouts import PayoutError
from escrow.services.providers import NotchPayClient
from escrow.services.providers import NotchPayError
from escrow.services.providers import ProviderResult
from escrow.services.providers import STATUS_FAILED
from escrow.services.providers import STATUS_PENDING
from escrow.services.providers import STATUS_SUCCESSFUL
from escrow.services.providers.notchpay import NotchPayChannelUnavailable
from escrow.tasks import reconcile_pending_payouts
from logistics.models import Delivery
from marketplace.models import Category
from marketplace.models import Listing
from users.models import PayoutAccount
from users.models import User

CLIENT = "escrow.services.providers.notchpay.NotchPayClient"
REQUEST = "escrow.services.providers.notchpay.requests.request"


def transfer_result(status=STATUS_PENDING, reference="trf.1", **kwargs):
    return ProviderResult(
        provider_reference=reference, status=status, raw={"transfer": {}}, **kwargs
    )


def http_response(status_code, payload):
    response = Mock(status_code=status_code, ok=200 <= status_code < 300)
    response.json.return_value = payload
    response.text = str(payload)
    return response


class PayoutFixtures:
    def make_fixtures(self):
        self.buyer = User.objects.create_user("+237671000001", first_name="Acheteur")
        self.seller = User.objects.create_user("+237671000002", first_name="Vendeur")
        self.courier = User.objects.create_user(
            "+237671000003", first_name="Livreur", is_courier=True
        )
        category = Category.objects.create(name="Test", slug="spec02")
        self.listing = Listing.objects.create(
            seller=self.seller,
            title="Objet",
            description="d",
            price=1000,
            category=category,
        )

    def make_order(self, status="delivered"):
        order = Order.objects.create(
            buyer=self.buyer,
            listing=self.listing,
            item_price=Decimal("1000"),
            service_fee=Decimal("30"),
            shipping_fee=Decimal("500"),
            total_amount=Decimal("1530"),
            status=status,
        )
        # L'acheteur paie toujours en MTN, avec son propre numéro.
        PaymentTransaction.objects.create(
            order=order,
            transaction_type="collect",
            amount=order.total_amount,
            channel="mtn",
            phone_number="+237671000001",
            status="successful",
        )
        return order

    def make_account(self, user, operator="orange", msisdn="+237690000000"):
        return PayoutAccount.objects.create(
            user=user,
            operator=operator,
            msisdn=msisdn,
            verified_at=timezone.now(),
            is_default=True,
        )

    def complete(self, order):
        OrderLifecycleService.complete_and_release(order.id, actor=self.buyer)
        return Payout.objects.get(idempotency_key=f"release:{order.id}")

    def make_due(self, payout):
        Payout.objects.filter(pk=payout.pk).update(next_attempt_at=None)

    def age(self, payout, **delta):
        past = timezone.now() - timedelta(**delta)
        Payout.objects.filter(pk=payout.pk).update(
            submitted_at=past, next_attempt_at=past
        )


@override_settings(PAYMENT_PROVIDER="notchpay")
class PayoutTestCase(PayoutFixtures, TestCase):
    def setUp(self):
        cache.clear()
        self.make_fixtures()
        self.transfer = self.start_patch(f"{CLIENT}.initialize_transfer")
        self.transfer.return_value = transfer_result()
        self.verify = self.start_patch(f"{CLIENT}.verify_transfer")
        self.channels = self.start_patch(f"{CLIENT}.unavailable_payout_channels")
        self.channels.return_value = set()

    def start_patch(self, target):
        patcher = patch(target)
        self.addCleanup(patcher.stop)
        return patcher.start()


class PayoutIntentionTests(PayoutTestCase):
    def test_crash_right_after_commit_keeps_the_payout_and_the_safety_net_sends_it(
        self,
    ):
        # `on_commit` n'est jamais exécuté dans un TestCase : exactement l'effet d'un process
        # tué juste après le commit.
        self.make_account(self.seller)
        payout = self.complete(self.make_order())

        self.assertEqual(payout.status, "requested")
        self.assertEqual(payout.amount, Decimal("970"))
        self.transfer.assert_not_called()

        self.assertEqual(reconcile_pending_payouts(), (0, 1))

        payout.refresh_from_db()
        self.assertEqual(payout.status, "submitted")
        self.assertEqual(payout.provider_reference, "trf.1")

    def test_completion_and_payout_are_recorded_together_or_not_at_all(self):
        order = self.make_order()
        with patch(
            "escrow.services.order_lifecycle.request_seller_payout",
            side_effect=RuntimeError,
        ):
            with self.assertRaises(RuntimeError):
                OrderLifecycleService.complete_and_release(order.id, actor=self.buyer)

        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")

    def test_repeated_completion_creates_a_single_payout(self):
        order = self.make_order()
        self.complete(order)
        self.complete(order)
        self.assertEqual(Payout.objects.filter(order=order).count(), 1)

    def test_no_payout_from_an_invalid_status(self):
        order = self.make_order(status="shipped")
        with self.assertRaises(OrderLifecycleError):
            OrderLifecycleService.complete_and_release(order.id, actor=self.buyer)
        self.assertFalse(Payout.objects.exists())

    def test_delivery_records_the_courier_payout_without_calling_the_provider(self):
        order = self.make_order(status="shipped")
        delivery = Delivery.objects.create(order=order, courier=self.courier)

        OrderLifecycleService.mark_delivered(order.id, actor=self.courier)
        OrderLifecycleService.mark_delivered(order.id, actor=self.courier)

        payout = Payout.objects.get(order=order)
        self.assertEqual(payout.idempotency_key, f"courier_payout:{delivery.id}")
        self.assertEqual(payout.beneficiary, self.courier)
        self.assertEqual(payout.amount, Decimal("500"))
        self.transfer.assert_not_called()

    def test_broker_down_does_not_break_the_completion(self):
        order = self.make_order()
        with (
            patch("escrow.tasks.execute_payout.delay", side_effect=ConnectionError),
            patch(
                "escrow.services.order_lifecycle.send_push_notification_task.delay",
                side_effect=ConnectionError,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            payout = self.complete(order)
        self.assertEqual(payout.status, "requested")

    def test_order_with_a_payout_cannot_be_deleted(self):
        from django.db.models import ProtectedError

        order = Order.objects.create(
            buyer=self.buyer,
            listing=self.listing,
            item_price=1000,
            service_fee=30,
            total_amount=1030,
            status="delivered",
        )
        self.complete(order)
        with self.assertRaises(ProtectedError):
            order.delete()


class PayoutDestinationTests(PayoutTestCase):
    def test_seller_is_paid_on_their_own_account_not_the_buyer_operator(self):
        self.make_account(self.seller, "orange", "+237690000000")
        payout = self.complete(self.make_order())

        payouts.execute_payout(payout.pk)

        sent = self.transfer.call_args.kwargs
        self.assertEqual(sent["channel"], "orange")
        self.assertEqual(sent["account_number"], "+237690000000")
        self.assertEqual(sent["amount"], Decimal("970"))
        self.assertEqual(sent["reference"], payout.idempotency_key)

    def test_without_account_funds_are_held_and_the_seller_is_reminded(self):
        payout = self.complete(self.make_order())
        with (
            patch("escrow.services.payouts.send_push_notification_task.delay") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            payouts.execute_payout(payout.pk)
            payouts.execute_payout(payout.pk)  # pas encore dû : aucun second push

        payout.refresh_from_db()
        self.assertGreater(payout.next_attempt_at, timezone.now() + timedelta(days=2))
        self.assertEqual(
            (payout.status, payout.hold_reason, payout.attempts),
            ("requested", "no_account", 0),
        )
        self.transfer.assert_not_called()
        push.assert_called_once()

    def test_funds_held_for_a_week_raise_an_alert(self):
        payout = self.complete(self.make_order())
        payouts.execute_payout(payout.pk)
        with self.assertNoLogs("escrow.services.payouts", "ERROR"):
            payouts.alert_stuck_payouts()
        Payout.objects.update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(payouts.held_payouts().count(), 1)
        with self.assertLogs("escrow.services.payouts", "ERROR"):
            payouts.alert_stuck_payouts()
        self.assertEqual(payouts.alert_stuck_payouts(), 0)

    def test_operator_closed_at_send_time_notifies_once_and_spaces_the_calls(self):
        self.make_account(self.seller, "orange")
        payout = self.complete(self.make_order())
        self.transfer.side_effect = NotchPayChannelUnavailable("closed")
        delays = []
        with (
            patch("escrow.services.payouts.send_push_notification_task.delay") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            for _ in range(3):
                self.make_due(payout)
                payouts.execute_payout(payout.pk)
                payout.refresh_from_db()
                delays.append(payout.next_attempt_at - timezone.now())
        push.assert_called_once()
        self.assertEqual(payout.attempts, 0)
        self.assertEqual(delays, sorted(delays))
        self.assertGreater(delays[-1], timedelta(hours=5))

    def test_unverified_account_is_never_used(self):
        PayoutAccount.objects.create(
            user=self.seller, operator="mtn", msisdn="+237670000000"
        )
        payout = self.complete(self.make_order())
        payouts.execute_payout(payout.pk)
        self.transfer.assert_not_called()

    def test_activating_an_account_releases_held_payouts_only(self):
        held = self.complete(self.make_order())
        payouts.execute_payout(held.pk)
        old = self.make_account(self.seller, "mtn", "+237670000000")
        sent = self.complete(self.make_order())
        payouts.execute_payout(sent.pk)
        PayoutAccount.objects.filter(pk=old.pk).update(is_default=False)
        new = self.make_account(self.seller, "orange", "+237690000000")

        self.assertEqual(payouts.release_held_payouts(self.seller.pk), 1)

        held.refresh_from_db()
        sent.refresh_from_db()
        self.assertEqual(held.payout_account, new)
        self.assertEqual(sent.payout_account, old)
        self.assertEqual(reconcile_pending_payouts()[1], 1)

    def test_closed_operator_holds_the_payout_until_it_reopens(self):
        self.make_account(self.seller, "orange")
        payout = self.complete(self.make_order())
        self.channels.return_value = {"orange"}

        payouts.execute_payout(payout.pk)

        payout.refresh_from_db()
        self.assertEqual(payout.hold_reason, "channel_unavailable")
        self.assertEqual(payout.attempts, 0)
        self.transfer.assert_not_called()

        self.channels.return_value = set()
        self.make_due(payout)
        reconcile_pending_payouts()
        payout.refresh_from_db()
        self.assertEqual((payout.status, payout.hold_reason), ("submitted", ""))


class PayoutOutcomeTests(PayoutTestCase):
    def setUp(self):
        super().setUp()
        self.make_account(self.seller)
        self.order = self.make_order()
        self.payout = self.complete(self.order)

    def send(self):
        self.make_due(self.payout)
        payouts.execute_payout(self.payout.pk)
        self.payout.refresh_from_db()

    def references(self):
        return [c.kwargs["reference"] for c in self.transfer.call_args_list]

    def test_unknown_outcome_is_never_sent_again_automatically(self):
        self.transfer.side_effect = NotchPayError("timeout")
        with self.assertLogs("escrow.services.payouts", "ERROR"):
            self.send()
        self.assertEqual(self.payout.status, "submitted")
        self.assertEqual(self.payout.provider_reference, "")

        self.age(self.payout, days=3)
        for _ in range(3):
            reconcile_pending_payouts()

        self.assertEqual(self.transfer.call_count, 1)
        self.verify.assert_not_called()
        with self.assertRaises(PayoutError):
            payouts.relaunch_payout(self.payout.pk, self.buyer)

    def test_unexpected_exception_and_missing_reference_are_unknown_outcomes(self):
        for outcome in (
            {"side_effect": KeyError("x")},
            {"return_value": transfer_result(reference=None)},
        ):
            with self.subTest(outcome=outcome):
                self.transfer.reset_mock(side_effect=True)
                self.transfer.configure_mock(**outcome)
                payout = self.complete(self.make_order())
                payouts.execute_payout(payout.pk)
                payout.refresh_from_db()
                self.assertEqual(payout.status, "submitted")
                self.assertTrue(payout.last_error)

    def test_process_killed_during_the_call_leaves_a_visible_trace(self):
        self.transfer.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.send()
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "submitted")
        self.assertEqual(self.payout.transactions.get().status, "pending")

        self.assertFalse(payouts.blocked_payouts().exists())  # encore « en cours »
        self.age(self.payout, minutes=10)
        with self.assertLogs("escrow.services.payouts", "ERROR") as logs:
            reconcile_pending_payouts()
        self.assertEqual(len(logs.output), 1)
        with self.assertNoLogs("escrow.services.payouts", "ERROR"):
            reconcile_pending_payouts()  # une alerte par jour, pas toutes les 5 min

    def test_confirmed_failures_are_retried_with_new_references_then_alerted(self):
        self.transfer.side_effect = lambda **kw: transfer_result(
            STATUS_FAILED, reference=f"trf.{kw['reference']}"
        )
        for _ in range(4):
            self.send()
            self.assertEqual(self.payout.status, "requested")
            self.assertGreater(self.payout.next_attempt_at, timezone.now())
        with self.assertLogs("escrow.services.payouts", "ERROR"):
            self.send()

        self.assertEqual(self.payout.status, "failed")
        self.send()
        reconcile_pending_payouts()
        key = f"release:{self.order.id}"
        self.assertEqual(
            self.references(), [key] + [f"{key}:attempt:{n}" for n in range(2, 6)]
        )

    def test_retry_waits_for_its_date(self):
        self.transfer.return_value = transfer_result(STATUS_FAILED)
        self.send()
        reconcile_pending_payouts()
        self.assertEqual(self.transfer.call_count, 1)

    def test_provider_confirms_success(self):
        self.send()
        self.verify.return_value = transfer_result(STATUS_SUCCESSFUL)
        self.age(self.payout, minutes=5)
        with (
            patch("escrow.services.payouts.send_push_notification_task.delay") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(reconcile_pending_payouts()[0], 1)
            reconcile_pending_payouts()

        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "succeeded")
        self.assertTrue(self.payout.transactions.get().is_success)
        self.verify.assert_called_once_with("trf.1")
        push.assert_called_once()
        self.assertEqual(push.call_args.kwargs["title"], "Paiement reçu")
        self.send()
        self.assertEqual(self.transfer.call_count, 1)

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=True)
    @patch("escrow.services.providers.kpay.KPayClient.verify_transfer")
    def test_the_provider_that_sent_the_payout_is_the_one_queried(self, kpay_verify):
        # PAYMENT_PROVIDER a changé depuis l'envoi : la référence NotchPay ne doit jamais
        # partir chez KPay.
        with override_settings(PAYMENT_PROVIDER="notchpay"):
            self.send()
        self.verify.return_value = transfer_result(STATUS_SUCCESSFUL)
        self.age(self.payout, minutes=5)
        reconcile_pending_payouts()
        self.verify.assert_called_once_with("trf.1")
        kpay_verify.assert_not_called()

    def test_provider_reports_failure_after_submission(self):
        self.send()
        self.verify.return_value = transfer_result(STATUS_FAILED)
        self.age(self.payout, minutes=5)
        reconcile_pending_payouts()
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "requested")
        self.assertEqual(self.payout.transactions.get().status, "failed")

    def test_reversed_transfer_waits_for_a_human(self):
        self.send()
        self.verify.return_value = transfer_result(STATUS_FAILED, needs_review=True)
        self.age(self.payout, minutes=5)
        reconcile_pending_payouts()
        reconcile_pending_payouts()
        self.payout.refresh_from_db()
        self.assertEqual((self.payout.status, self.payout.uncertain), ("failed", True))
        self.assertEqual(self.transfer.call_count, 1)

    def test_unreachable_provider_never_changes_the_state(self):
        self.send()
        self.verify.side_effect = NotchPayError("503")
        self.age(self.payout, minutes=5)
        reconcile_pending_payouts()
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "submitted")
        self.assertGreater(self.payout.next_attempt_at, timezone.now())

    def test_silent_provider_triggers_an_alert(self):
        self.send()
        self.verify.return_value = transfer_result()
        self.age(self.payout, hours=3)
        with self.assertLogs("escrow.services.payouts", "ERROR"):
            reconcile_pending_payouts()

    def test_one_broken_payout_does_not_block_the_others(self):
        other = self.complete(self.make_order())
        with patch(
            "escrow.services.payouts.execute_payout", side_effect=[RuntimeError, True]
        ) as execute:
            self.assertEqual(reconcile_pending_payouts(), (0, 1))
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(other.status, "requested")

    def test_database_refuses_a_second_live_attempt(self):
        self.send()
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentTransaction.objects.create(
                order=self.order,
                payout=self.payout,
                transaction_type="withdraw",
                amount=970,
                channel="mtn",
                status="pending",
            )

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=False)
    def test_disabled_provider_is_retried_later(self):
        self.send()
        self.assertEqual((self.payout.status, self.payout.attempts), ("requested", 1))
        self.assertIsNotNone(self.payout.next_attempt_at)


class PayoutInterventionTests(PayoutTestCase):
    def setUp(self):
        super().setUp()
        self.make_account(self.seller)
        self.payout = self.complete(self.make_order())
        self.staff = User.objects.create_user(
            "+237671000009", "motdepasse-solide-9", first_name="S", is_staff=True
        )

    def grant(self, *codenames):
        self.staff.user_permissions.add(
            *Permission.objects.filter(codename__in=codenames)
        )
        self.client.force_login(self.staff)

    def set_state(self, **fields):
        Payout.objects.filter(pk=self.payout.pk).update(**fields)

    def run_action(self, action):
        return self.client.post(
            reverse("admin:escrow_payout_changelist"),
            {"action": action, "_selected_action": [str(self.payout.pk)]},
        )

    def lose_response(self):
        self.transfer.side_effect = NotchPayError("timeout")
        payouts.execute_payout(self.payout.pk)
        self.transfer.side_effect = None
        self.age(self.payout, minutes=10)

    def test_staff_without_the_permission_cannot_relaunch(self):
        self.set_state(status="failed", attempts=5)
        self.grant("view_payout", "change_payout")
        for action in ("relaunch", "relaunch_not_sent"):
            self.run_action(action)
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "failed")

    def test_staff_with_the_permission_relaunches_a_failed_payout(self):
        self.set_state(status="failed", attempts=5)
        self.grant("view_payout", "relaunch_payout")
        self.run_action("relaunch")
        self.payout.refresh_from_db()
        self.assertEqual((self.payout.status, self.payout.attempts), ("requested", 0))

    def test_only_failed_payouts_can_be_relaunched(self):
        for status in ("requested", "succeeded", "cancelled", "submitted"):
            with self.subTest(status=status):
                self.set_state(status=status, submitted_at=timezone.now())
                with self.assertRaises(PayoutError):
                    payouts.relaunch_payout(
                        self.payout.pk, self.staff, confirmed_not_sent=True
                    )

    def test_unknown_outcome_needs_an_explicit_confirmation(self):
        self.lose_response()
        self.grant("view_payout", "relaunch_payout")
        self.run_action("relaunch")
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "submitted")

        self.run_action("relaunch_not_sent")
        payouts.execute_payout(self.payout.pk)
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.provider_reference, "trf.1")
        self.assertEqual(
            sorted(self.payout.transactions.values_list("status", flat=True)),
            ["failed", "pending"],
        )

    def test_a_call_still_in_flight_cannot_be_declared_not_sent(self):
        self.lose_response()
        self.set_state(submitted_at=timezone.now())
        with self.assertRaises(PayoutError):
            payouts.relaunch_payout(self.payout.pk, self.staff, confirmed_not_sent=True)

    def test_payout_stuck_with_a_reference_has_a_way_out(self):
        payouts.execute_payout(self.payout.pk)
        self.age(self.payout, minutes=30)
        with self.assertRaises(PayoutError):  # trop tôt : le transfert suit son cours
            payouts.relaunch_payout(self.payout.pk, self.staff, confirmed_not_sent=True)
        self.age(self.payout, hours=3)
        with self.assertRaises(PayoutError):  # sans attestation
            payouts.relaunch_payout(self.payout.pk, self.staff)

        self.verify.return_value = transfer_result()
        with self.assertRaises(PayoutError):  # le fournisseur le dit encore en cours
            payouts.relaunch_payout(self.payout.pk, self.staff, confirmed_not_sent=True)
        self.verify.side_effect = NotchPayError("404")
        payouts.relaunch_payout(self.payout.pk, self.staff, confirmed_not_sent=True)

        self.transfer.return_value = transfer_result(reference="trf.2")
        payouts.execute_payout(self.payout.pk)
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.provider_reference, "trf.2")

    def test_uncertain_failure_needs_the_attestation(self):
        self.set_state(status="failed", uncertain=True)
        self.grant("view_payout", "relaunch_payout")
        self.run_action("relaunch")
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "failed")
        self.run_action("relaunch_not_sent")
        self.payout.refresh_from_db()
        self.assertEqual(
            (self.payout.status, self.payout.uncertain), ("requested", False)
        )

    def test_attestation_is_refused_when_the_provider_says_paid(self):
        payouts.execute_payout(self.payout.pk)
        self.age(self.payout, hours=3)
        self.verify.return_value = transfer_result(STATUS_SUCCESSFUL)
        with self.assertRaises(PayoutError):
            payouts.relaunch_payout(self.payout.pk, self.staff, confirmed_not_sent=True)
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "succeeded")

    def test_success_found_after_a_manual_relaunch_is_never_silent(self):
        payouts.execute_payout(self.payout.pk)
        self.age(self.payout, hours=3)

        def verify(reference):
            if self.verify.call_count == 1:  # la relance tombe pendant la vérification
                payouts.relaunch_payout(
                    self.payout.pk, self.staff, confirmed_not_sent=True
                )
                return transfer_result(STATUS_SUCCESSFUL)
            raise NotchPayError("503")

        self.verify.side_effect = verify
        with self.assertLogs("escrow.services.payouts", "ERROR"):
            payouts.refresh_payout(self.payout.pk)
        reconcile_pending_payouts()
        self.payout.refresh_from_db()
        self.assertEqual((self.payout.status, self.payout.uncertain), ("failed", True))
        self.assertEqual(self.transfer.call_count, 1)

    def test_late_response_during_a_second_attempt_stops_automatic_retries(self):
        calls = []

        def transfer(**kwargs):
            calls.append(kwargs["reference"])
            if len(calls) == 1:
                self.age(self.payout, minutes=10)
                payouts.relaunch_payout(
                    self.payout.pk, self.staff, confirmed_not_sent=True
                )
                payouts.execute_payout(self.payout.pk)
            return transfer_result(reference=f"trf.{len(calls)}.{kwargs['reference']}")

        self.transfer.side_effect = transfer
        payouts.execute_payout(self.payout.pk)
        self.verify.return_value = transfer_result(STATUS_FAILED)
        self.age(self.payout, minutes=5)
        reconcile_pending_payouts()
        reconcile_pending_payouts()
        self.payout.refresh_from_db()
        self.assertEqual((self.payout.status, self.payout.uncertain), ("failed", True))
        self.assertEqual(len(calls), 2)

    def test_uncertain_failure_already_paid_can_be_closed(self):
        paid = dict(
            reference="trf.paid",
            amount=Decimal("970"),
            merchant_reference=self.payout.idempotency_key,
        )
        self.grant("view_payout", "relaunch_payout")
        self.set_state(status="failed", uncertain=True)
        # Un transfert qui n'a pas abouti ne prouve aucun paiement.
        for status in (STATUS_PENDING, STATUS_FAILED):
            self.verify.return_value = transfer_result(status, **paid)
            self.assertEqual(self.attach("trf.paid").status_code, 200)

        self.verify.return_value = transfer_result(STATUS_SUCCESSFUL, **paid)
        self.assertEqual(self.attach("trf.paid").status_code, 302)

        self.payout.refresh_from_db()
        self.assertEqual(
            (self.payout.status, self.payout.uncertain), ("succeeded", False)
        )
        self.assertEqual(self.payout.transactions.get().status, "successful")
        self.transfer.assert_not_called()

    def test_certain_failure_cannot_receive_a_transfer(self):
        self.set_state(status="failed", uncertain=False)
        self.payout.refresh_from_db()
        with self.assertRaises(PayoutError):
            payouts.fetch_transfer_to_attach(self.payout, "trf.x", attested=True)

    def test_paid_line_of_the_old_system_closes_the_payout(self):
        old = PaymentTransaction.objects.create(
            order=self.payout.order,
            transaction_type="withdraw",
            external_ref="trf.old",
            amount=970,
            channel="mtn",
            status="successful",
        )
        payouts.execute_payout(self.payout.pk)
        self.payout.refresh_from_db()
        self.verify.return_value = transfer_result(
            STATUS_SUCCESSFUL, reference="trf.old", amount=Decimal("970")
        )
        result = payouts.fetch_transfer_to_attach(self.payout, "trf.old", attested=True)
        payouts.attach_transfer(self.payout.pk, "trf.old", result, self.staff)
        self.payout.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual(self.payout.status, "succeeded")
        self.assertEqual(old.payout, self.payout)

    def test_late_response_blocks_the_relaunch(self):
        def slow_transfer(**kwargs):
            self.age(self.payout, minutes=10)
            payouts.relaunch_payout(self.payout.pk, self.staff, confirmed_not_sent=True)
            return transfer_result(reference="trf.late")

        self.transfer.side_effect = slow_transfer
        payouts.execute_payout(self.payout.pk)
        reconcile_pending_payouts()

        self.payout.refresh_from_db()
        self.assertEqual((self.payout.status, self.payout.uncertain), ("failed", True))
        self.assertEqual(self.payout.transactions.get().provider_reference, "trf.late")
        self.assertEqual(self.transfer.call_count, 1)

    def attach(self, reference="trf.lost", **extra):
        return self.client.post(
            reverse("admin:escrow_payout_change", args=[self.payout.pk]),
            {"provider_reference": reference, "status": "cancelled", "amount": "1"}
            | extra,
        )

    def test_lost_transfer_is_attached_after_control(self):
        self.lose_response()
        self.grant("view_payout", "relaunch_payout")
        self.verify.return_value = transfer_result(
            STATUS_SUCCESSFUL,
            reference="trf.lost",
            amount=Decimal("970"),
            merchant_reference=self.payout.idempotency_key,
        )
        self.assertEqual(self.attach().status_code, 302)
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "succeeded")
        self.assertEqual(self.payout.provider_reference, "trf.lost")
        self.assertEqual(self.payout.amount, Decimal("970"))

    def test_missing_merchant_reference_needs_an_attestation(self):
        self.lose_response()
        self.grant("view_payout", "relaunch_payout")
        self.verify.return_value = transfer_result(STATUS_FAILED, amount=Decimal("970"))
        self.assertEqual(self.attach().status_code, 200)
        self.assertEqual(self.attach(attested="on").status_code, 302)
        # Transfert échoué rattaché à la main : aucune relance automatique.
        reconcile_pending_payouts()
        self.payout.refresh_from_db()
        self.assertEqual((self.payout.status, self.payout.uncertain), ("failed", True))
        self.assertEqual(self.transfer.call_count, 1)

    def test_a_historical_transfer_cannot_be_attached_twice(self):
        self.lose_response()
        PaymentTransaction.objects.create(
            order=self.make_order(),
            transaction_type="withdraw",
            external_ref="trf.lost",
            amount=970,
            channel="mtn",
            status="successful",
        )
        self.payout.refresh_from_db()
        with self.assertRaises(PayoutError):
            payouts.fetch_transfer_to_attach(self.payout, "trf.lost", attested=True)
        self.verify.assert_not_called()

    def test_a_transfer_from_another_operation_is_refused(self):
        self.lose_response()
        self.grant("view_payout", "relaunch_payout")
        for wrong in (
            {"amount": Decimal("970"), "merchant_reference": "release:autre"},
            {"amount": Decimal("1")},
            {},
        ):
            with self.subTest(wrong=wrong):
                self.verify.return_value = transfer_result(STATUS_SUCCESSFUL, **wrong)
                self.assertEqual(self.attach().status_code, 200)
                self.payout.refresh_from_db()
                self.assertEqual(self.payout.status, "submitted")

    def test_payouts_cannot_be_created_edited_or_deleted_by_hand(self):
        self.grant("view_payout", "relaunch_payout", "add_payout", "delete_payout")
        args = [self.payout.pk]
        self.assertEqual(
            self.client.get(reverse("admin:escrow_payout_add")).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                reverse("admin:escrow_payout_delete", args=args), {"post": "yes"}
            ).status_code,
            403,
        )
        self.attach()  # le reversement n'attend pas de référence
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.status, "requested")
        self.assertEqual(self.payout.provider_reference, "")


@override_settings(PAYMENT_PROVIDER="notchpay")
class NotchPayTransferErrorTests(PayoutFixtures, TestCase):
    """Classement des réponses NotchPay : seul un refus certain autorise un nouvel envoi."""

    def setUp(self):
        cache.clear()
        self.make_fixtures()
        self.make_account(self.seller)

    def send(self, transfer, channels=None):
        def respond(method, url, **kwargs):
            if url.endswith("/channels"):
                return http_response(200, channels or {"items": []})
            if isinstance(transfer, Exception):
                raise transfer
            return transfer

        payout = self.complete(self.make_order())
        with patch(REQUEST, side_effect=respond) as request:
            payouts.execute_payout(payout.pk)
        payout.refresh_from_db()
        sent = [c for c in request.call_args_list if c.args[1].endswith("/transfers")]
        return payout, sent

    def test_classification(self):
        unreadable = http_response(201, {})
        unreadable.json.side_effect = ValueError
        cases = {
            "timeout": (requests.Timeout(), "submitted", ""),
            "500": (http_response(500, {}), "submitted", ""),
            "illisible": (unreadable, "submitted", ""),
            "référence déjà prise": (
                http_response(422, {"message": "The reference has already been taken"}),
                "submitted",
                "",
            ),
            "409": (http_response(409, {}), "submitted", ""),
            "401": (http_response(401, {}), "requested", ""),
            "numéro refusé": (
                http_response(422, {"message": "Invalid CM Mobile Money"}),
                "failed",
                "",
            ),
            "solde insuffisant": (
                http_response(422, {"message": "Insufficient balance"}),
                "requested",
                "",
            ),
            "canal fermé": (
                http_response(422, {"message": "The selected channel is invalid."}),
                "requested",
                "channel_unavailable",
            ),
        }
        for name, (response, status, hold) in cases.items():
            with self.subTest(name):
                payout, sent = self.send(response)
                self.assertEqual((payout.status, payout.hold_reason), (status, hold))
                self.assertEqual(len(sent), 1)

    def test_reversed_transfer_is_flagged_for_review(self):
        payload = {"transfer": {"reference": "trf.1", "status": "reversed"}}
        with patch(REQUEST, return_value=http_response(200, payload)):
            result = NotchPayClient().verify_transfer("trf.1")
        self.assertEqual((result.status, result.needs_review), (STATUS_FAILED, True))

    def test_channel_list_formats(self):
        closed = {"id": "cm.orange", "payout": 0}
        cases = [
            ({"items": [closed, {"id": "cm.mtn", "payout": 1}]}, {"orange"}),
            ({"channels": [{"code": "cm.orange", "payout": False}]}, {"orange"}),
            ({"data": {"cm.orange": {"payout": "0"}}}, {"orange"}),
            ([closed], {"orange"}),
            ({"items": [{"id": "cm.orange"}]}, set()),  # information absente
            ({"message": "?"}, set()),
            ([None, "x"], set()),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                cache.clear()
                with patch(REQUEST, return_value=http_response(200, payload)):
                    self.assertEqual(
                        NotchPayClient().unavailable_payout_channels(), expected
                    )

    def test_channel_list_is_cached_and_its_failure_does_not_block(self):
        with patch(REQUEST, return_value=http_response(500, {})):
            self.assertEqual(NotchPayClient().unavailable_payout_channels(), set())
        payload = {"items": [{"id": "cm.orange", "payout": 0}]}
        with patch(REQUEST, return_value=http_response(200, payload)) as request:
            for _ in range(2):
                self.assertEqual(
                    NotchPayClient().unavailable_payout_channels(), {"orange"}
                )
        self.assertEqual(request.call_count, 1)


@override_settings(PAYMENT_PROVIDER="notchpay")
class ConcurrentExecutionTests(PayoutFixtures, TransactionTestCase):
    def test_two_simultaneous_executions_call_the_provider_once(self):
        cache.clear()
        self.make_fixtures()
        self.make_account(self.seller)
        with (
            patch("escrow.tasks.execute_payout.delay"),
            patch("escrow.services.order_lifecycle.send_push_notification_task.delay"),
        ):
            payout = self.complete(self.make_order())

        barrier = threading.Barrier(2, timeout=10)
        errors = []

        def unavailable(_client):
            barrier.wait()  # les deux exécutions arrivent ensemble devant le verrou
            return set()

        def run():
            try:
                payouts.execute_payout(payout.pk)
            except Exception as exc:
                errors.append(exc)
            finally:
                connection.close()

        with (
            patch(f"{CLIENT}.unavailable_payout_channels", unavailable),
            patch(
                f"{CLIENT}.initialize_transfer", return_value=transfer_result()
            ) as transfer,
        ):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(transfer.call_count, 1)
        self.assertEqual(payout.transactions.count(), 1)


class ConcurrentCompletionTests(PayoutFixtures, TransactionTestCase):
    def test_two_simultaneous_confirmations_record_one_payout(self):
        self.make_fixtures()
        order = self.make_order()
        barrier = threading.Barrier(2, timeout=10)
        errors = []

        def run():
            try:
                barrier.wait()
                OrderLifecycleService.complete_and_release(order.id, actor=self.buyer)
            except Exception as exc:
                errors.append(exc)
            finally:
                connection.close()

        with (
            patch("escrow.tasks.execute_payout.delay") as execute,
            patch("escrow.services.order_lifecycle.send_push_notification_task.delay"),
        ):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(Payout.objects.filter(order=order).count(), 1)
        execute.assert_called_once()


@override_settings(PAYMENT_PROVIDER="notchpay")
class HistoryMigrationTests(PayoutFixtures, TestCase):
    """Reprise des reversements existants : tout est repris, rien n'est rejoué."""

    def setUp(self):
        self.make_fixtures()

    def migrate(self):
        module = importlib.import_module("escrow.migrations.0014_payouts_from_history")
        module.create_payouts(django_apps, None)

    def row(self, order, status, **kwargs):
        return PaymentTransaction.objects.create(
            order=order,
            transaction_type=kwargs.pop("transaction_type", "withdraw"),
            amount=970,
            channel="mtn",
            status=status,
            **kwargs,
        )

    def test_history_is_converted_without_any_new_transfer(self):
        pending, paid, failed, lost = (
            self.make_order(status="completed") for _ in range(4)
        )
        self.make_order(status="paid_escrow")
        self.row(pending, "failed")
        self.row(pending, "pending", external_ref="trf.old", provider="notchpay")
        # Double reversement historique : les deux lignes restent dans le journal.
        self.row(paid, "successful", external_ref="trf.a")
        self.row(paid, "pending", external_ref="trf.b")
        self.row(failed, "failed")
        Delivery.objects.create(order=lost, courier=self.courier, status="delivered")

        self.migrate()

        status = dict(
            Payout.objects.filter(kind="seller").values_list("order_id", "status")
        )
        self.assertEqual(
            status,
            {
                pending.id: "submitted",
                paid.id: "succeeded",
                failed.id: "failed",
                lost.id: "failed",
            },
        )
        self.assertEqual(Payout.objects.get(kind="courier").status, "failed")
        self.assertEqual(
            Payout.objects.get(order=pending).provider_reference, "trf.old"
        )

        with (
            patch(f"{CLIENT}.initialize_transfer") as transfer,
            patch(
                f"{CLIENT}.verify_transfer",
                return_value=transfer_result(STATUS_SUCCESSFUL, reference="trf.old"),
            ),
        ):
            reconcile_pending_payouts()
        transfer.assert_not_called()
        self.assertEqual(Payout.objects.get(order=pending).status, "succeeded")

    def test_a_historical_failure_is_never_sent_again_without_attestation(self):
        single, double, timeout = (
            self.make_order(status="completed") for _ in range(3)
        )
        self.make_account(self.seller)
        self.row(single, "failed")
        self.row(single, "pending", external_ref="trf.s", provider="notchpay")
        self.row(double, "pending", external_ref="trf.a", provider="notchpay")
        self.row(double, "pending", external_ref="trf.b", provider="notchpay")
        self.row(timeout, "failed", raw_response={"error": "payout_call_failed"})
        self.migrate()

        with (
            patch(f"{CLIENT}.initialize_transfer") as transfer,
            patch(
                f"{CLIENT}.verify_transfer",
                return_value=transfer_result(STATUS_FAILED),
            ),
            patch(f"{CLIENT}.unavailable_payout_channels", return_value=set()),
        ):
            for _ in range(3):
                Payout.objects.update(next_attempt_at=None)
                Payout.objects.filter(status="submitted").update(
                    next_attempt_at=timezone.now()
                )
                reconcile_pending_payouts()
            transfer.assert_not_called()

        for payout in Payout.objects.filter(kind="seller"):
            with self.subTest(order=payout.order_id):
                self.assertEqual((payout.status, payout.uncertain), ("failed", True))
                with self.assertRaises(PayoutError):
                    payouts.relaunch_payout(payout.pk, self.buyer)

    def test_a_transfer_left_by_the_old_worker_blocks_the_new_one(self):
        # L'ancien worker tournait encore pendant la migration : sa ligne n'a pas de lien.
        self.make_account(self.seller)
        order = self.make_order()
        payout = self.complete(order)
        old = self.row(order, "pending", external_ref="trf.old")
        with (
            patch(f"{CLIENT}.initialize_transfer") as transfer,
            patch(f"{CLIENT}.unavailable_payout_channels", return_value=set()),
        ):
            payouts.execute_payout(payout.pk)
            transfer.assert_not_called()
            payout.refresh_from_db()
            self.assertEqual((payout.status, payout.uncertain), ("failed", True))

            # Déjà payé : même une attestation ne permet pas de payer une seconde fois.
            PaymentTransaction.objects.filter(pk=old.pk).update(status="successful")
            with self.assertRaises(PayoutError):
                payouts.relaunch_payout(payout.pk, self.buyer, confirmed_not_sent=True)

            PaymentTransaction.objects.filter(pk=old.pk).update(status="pending")
            payouts.relaunch_payout(payout.pk, self.buyer, confirmed_not_sent=True)
            transfer.return_value = transfer_result()
            payouts.execute_payout(payout.pk)
            transfer.assert_called_once()
