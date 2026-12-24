"""SPEC-05 lot 3 — changement de numéro, suppression de compte, fermeture des sessions."""

import re
import threading
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.db import transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from chat.models import Conversation
from companies.models import CompanyProfile
from escrow.models import Order
from escrow.models import Payout
from jobs.models import JobOffer
from logistics.models import Delivery
from logistics.services import notify_nearby_couriers
from marketplace.models import Category
from marketplace.models import Listing
from marketplace.stock import lock_listing
from notifications.models import DeviceToken
from users.models import PayoutAccount
from users.models import User
from users.services.deletion import DeletionRefused
from users.services.deletion import request_deletion
from users.tasks import send_account_deletion_notice

EMAIL = "awa@example.com"
PHONE = "+237670000001"
NEW_PHONE = "+237690000009"


class AccountBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = self.make_user(PHONE, email=EMAIL)
        self.other = self.make_user("+237670000002", email="ali@example.com")
        self.category = Category.objects.create(name="C", slug="spec05-lot3")
        self.listing = self.make_listing(self.user)
        self.client.force_authenticate(self.user)

    def make_user(self, phone, **fields):
        return User.objects.create_user(phone, first_name="A", last_name="T", **fields)

    def make_listing(self, seller):
        return Listing.objects.create(
            seller=seller,
            title="Objet",
            description="d",
            price=1000,
            category=self.category,
        )

    def make_order(self, buyer, listing, status):
        return Order.objects.create(
            buyer=buyer,
            listing=listing,
            item_price=1000,
            service_fee=30,
            total_amount=1030,
            status=status,
        )

    def last_code(self):
        return re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()


class PhoneChangeTests(AccountBase):
    """R-51 : sans SMS, le changement est confirmé par l'email vérifié du membre."""

    def ask(self, phone=NEW_PHONE):
        return self.client.post("/api/me/phone/change/", {"phone_number": phone})

    def confirm(self, code, phone=NEW_PHONE):
        return self.client.post(
            "/api/me/phone/confirm/", {"phone_number": phone, "otp_code": code}
        )

    def current_phone(self):
        self.user.refresh_from_db()
        return str(self.user.phone_number)

    def test_number_changes_once_confirmed_by_email(self):
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(mail.outbox[-1].to, [EMAIL])
        self.assertIn("+237 6 90 00 00 09", mail.outbox[-1].body)
        self.assertEqual(self.current_phone(), PHONE)

        response = self.confirm(self.last_code())

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["phone_number"], NEW_PHONE)
        self.assertEqual(self.current_phone(), NEW_PHONE)

    def test_payout_account_is_not_touched(self):
        account = PayoutAccount.objects.create(
            user=self.user,
            operator="mtn",
            msisdn=PHONE,
            verified_at=timezone.now(),
            is_default=True,
        )
        self.ask()
        self.confirm(self.last_code())
        account.refresh_from_db()
        self.assertEqual((str(account.msisdn), account.is_default), (PHONE, True))

    def test_code_only_confirms_the_number_it_was_sent_for(self):
        self.ask()
        response = self.confirm(self.last_code(), "+237690000008")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.current_phone(), PHONE)

    def test_invalid_numbers_are_refused(self):
        for phone in (str(self.other.phone_number), "+33612345678", "123", ""):
            with self.subTest(phone=phone):
                response = self.ask(phone)
                self.assertEqual(response.status_code, 400)
                self.assertIn("phone_number", response.data)
        self.assertEqual(mail.outbox, [])

    def test_unverified_registration_does_not_reserve_the_number(self):
        pending = self.make_user(NEW_PHONE, is_active=False, registration_pending=True)
        self.ask()
        self.assertEqual(self.confirm(self.last_code()).status_code, 200)
        self.assertFalse(User.objects.filter(pk=pending.pk).exists())


class AccountDeletionTests(AccountBase):
    """R-52 : désactivation immédiate, annulable en se reconnectant."""

    def delete(self):
        with (
            patch(
                "users.tasks.send_account_deletion_notice.delay",
                side_effect=send_account_deletion_notice,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return self.client.post("/api/me/delete/")

    def log_in(self):
        self.client.force_authenticate(None)
        self.client.post(reverse("otp-request"), {"email": EMAIL})
        return self.client.post(
            reverse("otp-verify"), {"email": EMAIL, "otp_code": self.last_code()}
        )

    def is_active(self):
        self.user.refresh_from_db()
        return self.user.is_active

    def test_account_is_disabled_at_once_and_sessions_are_closed(self):
        refresh = RefreshToken.for_user(self.user)
        rotated = self.client.post(
            reverse("token-refresh"), {"refresh": str(refresh)}
        ).data
        device = DeviceToken.objects.create(
            user=self.user, token="tok", platform="android"
        )

        response = self.delete()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(self.is_active())
        in_30_days = timezone.now() + timedelta(days=30)
        self.assertAlmostEqual(
            response.data["deletion_date"], in_30_days, delta=timedelta(minutes=1)
        )
        device.refresh_from_db()
        self.assertFalse(device.active)
        self.client.force_authenticate(None)
        me = self.client.get(
            "/api/me/", HTTP_AUTHORIZATION=f"Bearer {rotated['access']}"
        )
        self.assertEqual(me.status_code, 401)

        # Les anciennes sessions restent fermées même si le membre revient.
        self.assertEqual(self.log_in().status_code, 200)
        again = self.client.post(
            reverse("token-refresh"), {"refresh": rotated["refresh"]}
        )
        self.assertEqual(again.status_code, 401)

    def test_member_is_told_how_to_cancel(self):
        self.delete()
        self.assertEqual(mail.outbox[-1].to, [EMAIL])
        self.assertIn("reconnect", mail.outbox[-1].body)

    def test_logging_back_in_cancels_the_deletion(self):
        self.delete()
        response = self.log_in()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["deletion_cancelled"])
        self.assertTrue(self.is_active())
        self.assertIsNone(self.user.deletion_requested_at)
        self.assertFalse(self.log_in().data["deletion_cancelled"])

    def test_refused_while_an_order_is_in_progress(self):
        theirs = self.make_listing(self.other)
        for buyer, listing in ((self.user, theirs), (self.other, self.listing)):
            for status in Order.Status.values:
                with self.subTest(buyer=buyer.email, status=status):
                    order = self.make_order(buyer, listing, status)
                    finished = status in ("completed", "refunded", "cancelled")
                    response = self.delete()
                    self.assertEqual(response.status_code, 200 if finished else 409)
                    self.assertEqual(self.is_active(), not finished)
                    if not finished:
                        self.assertEqual(response.data["orders"], 1)
                    order.delete()
                    User.objects.filter(pk=self.user.pk).update(is_active=True)

    def test_refused_while_a_delivery_is_in_progress(self):
        order = self.make_order(self.other, self.make_listing(self.other), "shipped")
        delivery = Delivery.objects.create(
            order=order, courier=self.user, status="in_transit"
        )
        response = self.delete()
        self.assertEqual((response.status_code, response.data["deliveries"]), (409, 1))
        Delivery.objects.filter(pk=delivery.pk).update(status="delivered")
        self.assertEqual(self.delete().status_code, 200)

    def test_refused_while_money_is_owed(self):
        order = self.make_order(self.other, self.listing, "completed")
        payout = Payout.objects.create(
            order=order,
            kind="seller",
            beneficiary=self.user,
            amount=Decimal("970"),
            idempotency_key=f"release:{order.id}",
        )
        for status in ("requested", "submitted", "failed"):
            with self.subTest(status=status):
                Payout.objects.filter(pk=payout.pk).update(status=status)
                response = self.delete()
                self.assertEqual(
                    (response.status_code, response.data["payouts"]), (409, 1)
                )
        Payout.objects.filter(pk=payout.pk).update(status="succeeded")
        self.assertEqual(self.delete().status_code, 200)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_requires_authentication(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post("/api/me/delete/").status_code, 401)

    def test_email_and_number_stay_reserved_during_the_delay(self):
        self.delete()
        self.client.force_authenticate(None)
        response = self.client.post(
            reverse("register"),
            {
                "phone_number": PHONE,
                "email": EMAIL,
                "first_name": "B",
                "last_name": "T",
                "password": "motdepasse-solide-1",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data), {"email", "phone_number"})


class DeletionDuringOrderTests(TransactionTestCase):
    def test_deletion_waits_for_an_order_being_placed(self):
        seller = User.objects.create_user(PHONE, first_name="V", last_name="T")
        buyer = User.objects.create_user("+237670000002", first_name="A")
        listing = Listing.objects.create(
            seller=seller,
            title="Objet",
            description="d",
            price=1000,
            category=Category.objects.create(name="C", slug="spec05-lock"),
        )
        outcome = []

        def delete():
            try:
                outcome.append(request_deletion(seller))
            except DeletionRefused as exc:
                outcome.append(exc.commitments["orders"])
            finally:
                connection.close()

        thread = threading.Thread(target=delete)
        with transaction.atomic():
            lock_listing(listing.pk)
            thread.start()
            thread.join(timeout=1)
            # La commande n'est pas encore visible : la suppression attend au lieu de conclure.
            self.assertEqual(outcome, [])
            Order.objects.create(
                buyer=buyer,
                listing=listing,
                item_price=1000,
                service_fee=30,
                total_amount=1030,
            )
        thread.join(timeout=10)

        self.assertEqual(outcome, [1])
        seller.refresh_from_db()
        self.assertTrue(seller.is_active)


class InactiveMemberVisibilityTests(AccountBase):
    """Ce que publie un membre inactif (suppression demandée, ou compte désactivé par le
    staff) n'est plus proposé, et revient s'il se reconnecte."""

    def setUp(self):
        super().setUp()
        self.job = JobOffer.objects.create(
            recruiter=self.user, title="Poste", company_name="E", description="d"
        )
        self.company = CompanyProfile.objects.create(owner=self.user, name="E")
        self.client.force_authenticate(self.other)

    def set_active(self, is_active):
        User.objects.filter(pk=self.user.pk).update(is_active=is_active)

    def test_publications_are_hidden_then_come_back(self):
        self.client.post(f"/api/listings/{self.listing.pk}/toggle_favorite/")
        self.client.post(f"/api/job-offers/{self.job.pk}/toggle_favorite/")
        lists = (
            "/api/listings/",
            "/api/listings/favorites/",
            "/api/job-offers/",
            "/api/job-offers/favorites/",
        )
        details = (
            f"/api/listings/{self.listing.pk}/",
            f"/api/job-offers/{self.job.pk}/",
            f"/api/companies/{self.company.pk}/",
        )
        for is_active in (False, True):
            self.set_active(is_active)
            for url in lists:
                with self.subTest(url=url, is_active=is_active):
                    self.assertEqual(self.client.get(url).data["count"], is_active)
            for url in details:
                with self.subTest(url=url, is_active=is_active):
                    status = self.client.get(url).status_code
                    self.assertEqual(status, 200 if is_active else 404)

    def test_nothing_can_be_started_with_an_inactive_member(self):
        self.set_active(False)
        for url, payload in (
            ("/api/orders/", {"listing": str(self.listing.pk)}),
            ("/api/offers/", {"listing": str(self.listing.pk), "proposed_price": 900}),
            ("/api/chat/conversations/", {"listing": str(self.listing.pk)}),
            ("/api/job-applications/", {"job": str(self.job.pk), "message": "m"}),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, payload).status_code, 400)
        self.assertFalse(Order.objects.exists() or Conversation.objects.exists())

    def test_inactive_courier_gets_no_delivery(self):
        position = {"latitude": Decimal("4.05"), "longitude": Decimal("9.70")}
        courier = self.make_user(
            "+237670000003",
            is_courier=True,
            is_available=True,
            is_active=False,
            **position,
        )
        order = self.make_order(self.other, self.listing, "paid_escrow")
        delivery = Delivery.objects.create(
            order=order,
            pickup_latitude=position["latitude"],
            pickup_longitude=position["longitude"],
        )
        with patch("logistics.services.get_channel_layer") as layer:
            notify_nearby_couriers(delivery)
        layer.return_value.group_send.assert_not_called()

        self.client.force_authenticate(self.make_user("+237670000004", is_staff=True))
        response = self.client.post(
            f"/api/deliveries/{delivery.pk}/assign/", {"courier": str(courier.pk)}
        )
        self.assertEqual(response.status_code, 400)


class StaffDeactivationTests(AccountBase):
    def setUp(self):
        super().setUp()
        self.staff = self.make_user(
            "+237670000009", password="mdp-solide-9", is_staff=True
        )
        self.staff.user_permissions.set(
            Permission.objects.filter(codename__in=["view_user", "change_user"])
        )
        self.client.force_login(self.staff)

    def save_active(self, is_active):
        url = reverse("admin:users_user_change", args=[self.user.pk])
        form = self.client.get(url).context["adminform"].form
        data = {
            name: value
            for name in form.fields
            if (value := form.get_initial_for_field(form.fields[name], name))
            not in (None, False)
        }
        data.pop("is_active", None)
        if is_active:
            data["is_active"] = "on"
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, response.context)
        self.user.refresh_from_db()
        self.assertEqual(self.user.is_active, is_active)

    def test_banned_member_loses_every_session(self):
        refresh = str(RefreshToken.for_user(self.user))
        device = DeviceToken.objects.create(
            user=self.user, token="tok", platform="android"
        )
        self.save_active(False)
        device.refresh_from_db()
        self.assertFalse(device.active)
        User.objects.filter(pk=self.user.pk).update(is_active=True)
        response = self.client.post(reverse("token-refresh"), {"refresh": refresh})
        self.assertEqual(response.status_code, 401)

    def test_staff_decision_replaces_a_deletion_request(self):
        # Sinon un membre banni après être revenu pourrait se réactiver seul.
        User.objects.filter(pk=self.user.pk).update(
            is_active=False, deletion_requested_at=timezone.now()
        )
        self.save_active(True)
        self.assertIsNone(self.user.deletion_requested_at)
        self.save_active(False)
        self.client.logout()
        self.client.post(reverse("otp-request"), {"email": EMAIL})
        self.assertEqual(mail.outbox, [])
