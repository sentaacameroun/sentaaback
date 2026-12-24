"""SPEC-05 lot 1 — inscription et connexion par email, limites par identifiant."""

import re
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.cache import cache
from django.core.checks import run_checks
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt.tokens import RefreshToken

from users.models import User
from users.services.otpservice import OTPService
from users.tasks import purge_unverified_accounts
from users.tasks import send_email_changed_alert

EMAIL = "awa@example.com"
PHONE = "+237670000001"


class AuthBase(APITestCase):
    def setUp(self):
        cache.clear()

    def register(self, **fields):
        return self.client.post(
            reverse("register"),
            {
                "phone_number": PHONE,
                "first_name": "Awa",
                "last_name": "T",
                "email": EMAIL,
                "password": "motdepasse-solide-1",
                **fields,
            },
        )

    def request_code(self, email=EMAIL, **extra):
        return self.client.post(reverse("otp-request"), {"email": email}, **extra)

    def verify(self, code, email=EMAIL):
        return self.client.post(
            reverse("otp-verify"), {"email": email, "otp_code": code}
        )

    def last_code(self):
        return re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()

    def wrong_code(self):
        return f"{(int(self.last_code()) + 1) % 1_000_000:06d}"

    def make_user(self, email=EMAIL, phone=PHONE, **fields):
        return User.objects.create_user(
            phone, first_name="Awa", last_name="T", email=email, **fields
        )


class RegistrationTests(AuthBase):
    """R-49, R-50 : un compte ne sert qu'une fois son email prouvé."""

    def test_account_is_inactive_until_the_email_code_is_entered(self):
        response = self.register()

        self.assertEqual(response.status_code, 201, response.data)
        user = User.objects.get()
        self.assertFalse(user.is_active)
        self.assertEqual(mail.outbox[-1].to, [EMAIL])

        response = self.verify(self.last_code())

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("access", response.data)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(user.registration_pending)

    def test_email_is_required(self):
        for payload in ({"email": ""}, {"email": None}):
            with self.subTest(payload=payload):
                fields = {
                    "phone_number": PHONE,
                    "first_name": "A",
                    "last_name": "T",
                    "password": "x",
                    **payload,
                }
                response = self.client.post(reverse("register"), fields, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertIn("email", response.data)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(User.objects.exists())

    def test_unverified_account_gets_no_tokens(self):
        self.register()
        self.assertEqual(self.verify(self.wrong_code()).status_code, 400)
        self.assertFalse(User.objects.get().is_active)

    def test_code_can_be_requested_again_before_verification(self):
        self.register()
        self.request_code()
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(self.verify(self.last_code()).status_code, 200)

    def test_unverified_account_does_not_reserve_its_email_or_number(self):
        self.register()

        same_email = self.register(phone_number="+237670000002", first_name="B")
        self.assertEqual(same_email.status_code, 201, same_email.data)
        same_phone = self.register(email="autre@example.com", phone_number=PHONE)
        self.assertEqual(same_phone.status_code, 201, same_phone.data)
        replaced = self.register(
            email="autre@example.com", phone_number="+237670000002"
        )
        self.assertEqual(replaced.status_code, 201, replaced.data)

        self.assertEqual(User.objects.get().email, "autre@example.com")

    def test_active_account_keeps_its_email_and_number(self):
        self.make_user()
        for fields, error in (
            ({"phone_number": "+237670000002"}, "email"),
            ({"phone_number": "+237670000002", "email": EMAIL.upper()}, "email"),
            ({"email": "autre@example.com"}, "phone_number"),
        ):
            with self.subTest(fields=fields):
                response = self.register(**fields)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(set(response.data), {error})
        self.assertEqual(User.objects.count(), 1)

    def test_only_cameroon_numbers(self):
        response = self.register(phone_number="+33612345678")
        self.assertEqual(response.status_code, 400)
        self.assertIn("phone_number", response.data)

    def test_abandoned_registrations_are_purged(self):
        self.register()
        self.make_user("actif@example.com", "+237670000003")
        # Désactivé par le staff : ce n'est pas une inscription abandonnée.
        self.make_user("banni@example.com", "+237670000004", is_active=False)
        self.assertEqual(purge_unverified_accounts(), 0)

        User.objects.update(date_joined=timezone.now() - timedelta(hours=25))

        self.assertEqual(purge_unverified_accounts(), 1)
        self.assertEqual(
            set(User.objects.values_list("email", flat=True)),
            {"actif@example.com", "banni@example.com"},
        )


class EmailOnlyLoginTests(AuthBase):
    def test_email_is_not_case_sensitive(self):
        self.make_user("Awa@Example.com")
        self.request_code("AWA@example.COM")
        self.assertEqual(
            self.verify(self.last_code(), "awa@EXAMPLE.com").status_code, 200
        )

    def test_phone_login_is_closed(self):
        # Le numéro est déclaré, jamais prouvé : son vrai titulaire pourrait sinon entrer
        # dans le compte d'un autre.
        self.make_user()
        request = self.client.post(reverse("otp-request"), {"phone_number": PHONE})
        self.assertEqual(request.status_code, 400)
        OTPService.generate_otp(PHONE)
        verify = self.client.post(
            reverse("otp-verify"), {"phone_number": PHONE, "otp_code": "123456"}
        )
        self.assertEqual(verify.status_code, 400)
        self.assertIn("email", verify.data)

    def test_disabled_account_cannot_log_back_in(self):
        user = self.make_user()
        self.request_code()
        code = self.last_code()
        User.objects.filter(pk=user.pk).update(is_active=False)

        self.assertEqual(self.verify(code).status_code, 400)
        self.request_code()
        self.assertEqual(len(mail.outbox), 1)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_disabled_account_cannot_refresh_its_session(self):
        user = self.make_user()
        refresh = str(RefreshToken.for_user(user))
        User.objects.filter(pk=user.pk).update(is_active=False)
        response = self.client.post(reverse("token-refresh"), {"refresh": refresh})
        self.assertEqual(response.status_code, 401)


class OTPLimitTests(AuthBase):
    """R-47, R-48 : limites par identifiant, pas par adresse IP."""

    def test_right_code_is_refused_after_five_wrong_ones(self):
        self.make_user()
        self.request_code()
        good, wrong = self.last_code(), self.wrong_code()

        codes = [self.verify(wrong).status_code for _ in range(5)]

        self.assertEqual(codes, [400] * 5)
        response = self.verify(good)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 1700)
        # Un nouveau code ne lève pas le blocage.
        self.assertEqual(self.request_code().status_code, 429)

    def test_a_new_code_restores_the_attempts(self):
        self.make_user()
        self.request_code()
        for _ in range(4):
            self.verify(self.wrong_code())
        self.request_code()
        self.verify(self.wrong_code())
        self.assertEqual(self.verify(self.last_code()).status_code, 200)

    def test_code_is_single_use(self):
        self.make_user()
        self.request_code()
        code = self.last_code()
        self.assertEqual(self.verify(code).status_code, 200)
        self.assertEqual(self.verify(code).status_code, 400)

    def test_sends_are_limited_per_email_whatever_the_ip(self):
        self.make_user()
        codes = [
            self.request_code(
                HTTP_X_FORWARDED_FOR=f"10.0.0.{i}, 41.202.0.{i}, 172.18.0.2"
            )
            for i in range(4)
        ]
        self.assertEqual([r.status_code for r in codes], [200, 200, 200, 429])
        self.assertEqual(len(mail.outbox), 3)
        # Les autres ne sont pas touchés.
        self.assertEqual(self.request_code("autre@example.com").status_code, 200)

    @override_settings(OTP_SENDS_PER_WINDOW=100, OTP_SENDS_PER_DAY=4)
    def test_sends_are_limited_per_day(self):
        self.make_user()
        codes = [self.request_code().status_code for _ in range(5)]
        self.assertEqual(codes, [200] * 4 + [429])

    def test_limits_do_not_reveal_whether_an_account_exists(self):
        self.make_user()

        def journey(email):
            responses = [self.request_code(email) for _ in range(4)]
            responses += [self.verify("abcdef", email) for _ in range(6)]
            return [(r.status_code, set(r.data)) for r in responses]

        self.assertEqual(journey(EMAIL), journey("inconnu@example.com"))

    def test_code_is_not_stored_in_clear(self):
        with patch("users.services.otpservice.secrets.randbelow", return_value=482913):
            OTPService.generate_otp(EMAIL, channel="email")
        stored = [cache.get(key) for key in cache.keys("*")]
        self.assertTrue(stored)
        self.assertNotIn("482913", " ".join(map(str, stored)))

    def test_codes_are_bound_to_their_purpose(self):
        self.make_user()
        OTPService.generate_otp(EMAIL, channel="email", purpose="autre")
        self.assertEqual(self.verify(self.last_code()).status_code, 400)


class ClientIdentificationTests(AuthBase):
    """R-45, R-46 : adresse réelle du client, derrière les deux nginx."""

    def test_spoofed_forwarded_for_does_not_reset_the_ip_throttle(self):
        rates = {**SimpleRateThrottle.THROTTLE_RATES, "auth": "3/min"}
        with patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            statuses = [
                self.request_code(
                    f"u{i}@example.com",
                    # valeur inventée par le client, IP vue par la gateway, IP de la gateway
                    HTTP_X_FORWARDED_FOR=f"10.9.8.{i}, 41.202.0.1, 172.18.0.2",
                ).status_code
                for i in range(4)
            ]
        self.assertEqual(statuses, [200, 200, 200, 429])

    def test_users_behind_the_same_operator_address_are_not_blocked(self):
        statuses = {
            self.request_code(f"u{i}@example.com").status_code for i in range(20)
        }
        self.assertEqual(statuses, {200})


class EmailChangeTests(AuthBase):
    """R-54 : l'adresse ne change qu'une fois la nouvelle prouvée."""

    NEW = "nouvelle@example.com"

    def setUp(self):
        super().setUp()
        self.user = self.make_user()
        self.client.force_authenticate(self.user)

    def ask(self, email=NEW):
        return self.client.post("/api/me/email/change/", {"email": email})

    def confirm(self, code, email=NEW):
        with (
            patch(
                "users.tasks.send_email_changed_alert.delay",
                side_effect=send_email_changed_alert,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return self.client.post(
                "/api/me/email/confirm/", {"email": email, "otp_code": code}
            )

    def current_email(self):
        self.user.refresh_from_db()
        return self.user.email

    def test_email_cannot_be_changed_through_the_profile(self):
        response = self.client.patch("/api/me/", {"email": self.NEW, "first_name": "B"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.current_email(), EMAIL)
        self.assertEqual(self.user.first_name, "B")

    def test_email_changes_once_the_new_address_is_confirmed(self):
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(mail.outbox[-1].to, [self.NEW])
        code = self.last_code()
        self.assertEqual(self.confirm(self.wrong_code()).status_code, 400)
        self.assertEqual(self.current_email(), EMAIL)

        response = self.confirm(code)

        self.assertEqual(
            (response.status_code, response.data["email"]), (200, self.NEW)
        )
        self.assertEqual(self.current_email(), self.NEW)
        # L'ancienne adresse est prévenue : c'est elle qui ouvrait le compte.
        self.assertEqual(mail.outbox[-1].to, [EMAIL])

    def test_address_of_another_member_is_refused(self):
        self.make_user(self.NEW, "+237670000002")
        self.assertEqual(self.ask().status_code, 400)
        self.assertEqual(mail.outbox, [])

    def test_address_taken_in_the_meantime_is_refused(self):
        self.ask()
        code = self.last_code()
        self.make_user(self.NEW, "+237670000002")
        self.assertEqual(self.confirm(code).status_code, 400)
        self.assertEqual(self.current_email(), EMAIL)

    def test_code_only_works_for_its_owner_and_not_for_login(self):
        self.ask()
        code = self.last_code()
        other = self.make_user("autre@example.com", "+237670000002")
        self.client.force_authenticate(other)
        self.assertEqual(self.confirm(code).status_code, 400)
        self.client.force_authenticate(None)
        self.assertEqual(self.verify(code, self.NEW).status_code, 400)
        self.assertEqual(self.confirm(code).status_code, 401)


class AdminIdentityTests(AuthBase):
    """L'email ouvre le compte : le modifier dans l'admin demande un droit dédié."""

    def setUp(self):
        super().setUp()
        self.member = self.make_user()
        self.staff = User.objects.create_user(
            "+237670000009",
            "mdp-solide-9",
            first_name="S",
            last_name="T",
            is_staff=True,
        )
        self.grant("view_user", "change_user")
        self.client.force_login(self.staff)

    def grant(self, *codenames):
        permissions = Permission.objects.filter(codename__in=codenames)
        self.assertEqual(len(permissions), len(codenames))
        self.staff.user_permissions.add(*permissions)

    def editable_fields(self):
        url = reverse("admin:users_user_change", args=[self.member.pk])
        return set(self.client.get(url).context["adminform"].form.fields)

    def test_change_user_is_not_enough_to_change_email_or_phone(self):
        fields = self.editable_fields()
        self.assertIn("first_name", fields)
        self.assertTrue({"email", "phone_number"}.isdisjoint(fields))

    def test_support_with_the_permission_can_fix_them(self):
        self.grant("change_identity")
        self.assertLessEqual({"email", "phone_number"}, self.editable_fields())


class EmailBackendCheckTests(APITestCase):
    def warnings(self):
        return [m.id for m in run_checks(tags=["users"])]

    def test_warns_when_codes_would_only_be_written_to_the_logs(self):
        console = "django.core.mail.backends.console.EmailBackend"
        with override_settings(DEBUG=False, EMAIL_BACKEND=console):
            self.assertEqual(self.warnings(), ["users.W001"])
        with override_settings(DEBUG=True, EMAIL_BACKEND=console):
            self.assertEqual(self.warnings(), [])
        smtp = "django.core.mail.backends.smtp.EmailBackend"
        with override_settings(DEBUG=False, EMAIL_BACKEND=smtp):
            self.assertEqual(self.warnings(), [])

    def test_purge_is_scheduled(self):
        tasks = {entry["task"] for entry in settings.CELERY_BEAT_SCHEDULE.values()}
        self.assertIn("users.tasks.purge_unverified_accounts", tasks)
