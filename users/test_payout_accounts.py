"""Comptes de paiement (SPEC-02) : vérification par code, activation, accès."""

from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.db import IntegrityError
from django.db import transaction
from django.test import override_settings
from rest_framework.test import APITestCase

from escrow.models import Order
from escrow.models import Payout
from marketplace.models import Category
from marketplace.models import Listing
from users.models import PayoutAccount
from users.models import User
from users.services.otpservice import OTPService

URL = "/api/me/payout-accounts/"
NUMBER = "+237670000000"


@override_settings(SMS_BACKEND="console")
class PayoutAccountTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("+237671100001", first_name="Vendeur")
        self.other = User.objects.create_user("+237671100002", first_name="Autre")
        self.client.force_authenticate(self.user)

    def add(self, msisdn=NUMBER, operator="mtn", expected=201):
        with patch("users.services.otpservice.secrets.randbelow", return_value=123456):
            response = self.client.post(URL, {"operator": operator, "msisdn": msisdn})
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def verify(self, account_id, code="123456"):
        return self.client.post(f"{URL}{account_id}/verify/", {"otp_code": code})

    def test_new_account_is_unusable_until_verified(self):
        data = self.add()
        self.assertFalse(data["is_verified"] or data["is_default"])
        self.assertEqual(
            self.client.post(f"{URL}{data['id']}/set-default/").status_code, 400
        )
        self.assertEqual(self.verify(data["id"], "000000").status_code, 400)
        self.assertFalse(PayoutAccount.objects.get().is_default)

        response = self.verify(data["id"])

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["is_verified"] and response.data["is_default"])

    def test_code_goes_to_the_declared_number(self):
        with (
            override_settings(SMS_BACKEND="twilio"),
            patch("users.services.otpservice.TwilioSMSService.send_sms") as sms,
        ):
            self.client.post(URL, {"operator": "mtn", "msisdn": NUMBER})
        self.assertEqual(sms.call_args.args[0], NUMBER)

    def test_login_and_account_codes_are_not_interchangeable(self):
        # Le numéro déclaré est aussi le numéro de téléphone d'un autre membre.
        data = self.add(msisdn=str(self.other.phone_number))
        self.assertFalse(OTPService.verify_otp(str(self.other.phone_number), "123456"))

        with patch("users.services.otpservice.secrets.randbelow", return_value=654321):
            OTPService.generate_otp(str(self.other.phone_number))
        self.assertEqual(self.verify(data["id"], "654321").status_code, 400)

    def test_new_verified_account_replaces_the_previous_one(self):
        first = self.add()
        self.verify(first["id"])
        second = self.add("+237690000000", "orange")
        with (
            patch(
                "users.services.payoutaccounts.send_push_notification_task.delay"
            ) as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.verify(second["id"])
        self.assertEqual(
            str(PayoutAccount.objects.get(is_default=True).pk), second["id"]
        )
        push.assert_called_once()

        self.client.post(f"{URL}{first['id']}/set-default/")
        self.assertEqual(
            str(PayoutAccount.objects.get(is_default=True).pk), first["id"]
        )

    def test_same_number_twice_is_one_account(self):
        first = self.add()
        self.assertEqual(self.add(expected=200)["id"], first["id"])

    def test_invalid_input(self):
        for payload in (
            {"operator": "wave", "msisdn": NUMBER},
            {"operator": "mtn", "msisdn": "+33612345678"},
            {"operator": "mtn", "msisdn": "123"},
            {"operator": "mtn"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post(URL, payload).status_code, 400)

    def test_client_cannot_mark_an_account_verified(self):
        self.client.post(
            URL,
            {
                "operator": "mtn",
                "msisdn": NUMBER,
                "is_default": True,
                "verified_at": "2026-01-01T00:00:00Z",
                "user": str(self.other.pk),
            },
        )
        account = PayoutAccount.objects.get()
        self.assertEqual(account.user, self.user)
        self.assertFalse(account.is_default or account.verified_at)

    def test_accounts_of_others_are_out_of_reach(self):
        data = self.add()
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(URL).data, [])
        for action in ("", "verify/", "request-otp/", "set-default/"):
            url = f"{URL}{data['id']}/{action}"
            call = self.client.post if action else self.client.get
            self.assertEqual(call(url, {"otp_code": "123456"}).status_code, 404)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(URL).status_code, 401)

    def test_no_update_or_delete(self):
        url = f"{URL}{self.add()['id']}/"
        self.assertEqual(self.client.patch(url, {}).status_code, 405)
        self.assertEqual(self.client.delete(url).status_code, 405)

    def test_sms_quota(self):
        # Par membre, même en changeant de numéro à chaque envoi.
        codes = [
            self.client.post(
                URL, {"operator": "mtn", "msisdn": f"+2376700000{i:02d}"}
            ).status_code
            for i in range(11)
        ]
        self.assertEqual(codes[-1], 429)
        self.assertNotIn(429, codes[:10])

    def test_sms_quota_per_number(self):
        # Par numéro, même en changeant de compte (SPEC-05, R-47).
        for _ in range(3):
            self.client.post(URL, {"operator": "mtn", "msisdn": NUMBER})
        self.client.force_authenticate(self.other)
        response = self.client.post(URL, {"operator": "mtn", "msisdn": NUMBER})
        self.assertEqual(response.status_code, 429)

    def test_guessing_the_code_blocks_the_verification(self):
        data = self.add()
        # Le plafond par minute s'ajoute à celui des essais : écarté ici pour isoler le second.
        with patch("users.views.ScopedRateThrottle.allow_request", return_value=True):
            for _ in range(5):
                self.assertEqual(self.verify(data["id"], "000000").status_code, 400)
            self.assertEqual(self.verify(data["id"]).status_code, 429)
        self.assertFalse(PayoutAccount.objects.get().is_default)

    def test_database_allows_one_active_verified_account(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            PayoutAccount.objects.create(
                user=self.user, operator="mtn", msisdn=NUMBER, is_default=True
            )

    def test_verification_releases_the_waiting_payout(self):
        listing = Listing.objects.create(
            seller=self.user,
            title="Objet",
            description="d",
            price=1000,
            category=Category.objects.create(name="C", slug="payout-account"),
        )
        order = Order.objects.create(
            buyer=self.other,
            listing=listing,
            item_price=1000,
            service_fee=30,
            total_amount=1030,
            status="completed",
        )
        payout = Payout.objects.create(
            order=order,
            kind="seller",
            beneficiary=self.user,
            amount=Decimal("970"),
            idempotency_key=f"release:{order.id}",
            hold_reason="no_account",
        )
        data = self.add()
        with (
            patch("escrow.tasks.execute_payout.delay") as execute,
            patch("users.services.payoutaccounts.send_push_notification_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.verify(data["id"])

        execute.assert_called_once_with(str(payout.pk))
        payout.refresh_from_db()
        self.assertEqual(str(payout.payout_account_id), data["id"])
