"""Tests de l'habillage de l'admin : tableau de bord, navigation et écrans."""

from decimal import Decimal

from django.contrib import admin
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from back_sentaa.admin_ui import SIDEBAR_GROUPS
from back_sentaa.dashboard import format_money
from escrow.models import Dispute
from escrow.models import Order
from escrow.models import Payout
from jobs.models import JobApplication
from jobs.models import JobOffer
from logistics.models import Delivery
from marketplace.models import Category
from marketplace.models import Listing
from users.models import User


class AdminTestData(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            "+237670000001", "motdepasse-solide-1", first_name="Ada", last_name="Root"
        )
        cls.staff = User.objects.create_user(
            "+237670000002",
            "motdepasse-solide-2",
            first_name="Sam",
            last_name="Staff",
            is_staff=True,
        )
        cls.buyer = User.objects.create_user(
            "+237670000003",
            "motdepasse-solide-3",
            first_name="Awa",
            last_name="Buyer",
            courier_application_status="pending",
        )
        cls.category = Category.objects.create(name="Téléphones", slug="telephones")
        cls.listing = Listing.objects.create(
            seller=cls.superuser,
            category=cls.category,
            title="Annonce confidentielle",
            description="d",
            price=Decimal("50000.00"),
        )
        cls.orders = {
            status: Order.objects.create(
                buyer=cls.buyer,
                listing=cls.listing,
                item_price=Decimal(amount),
                service_fee=Decimal("0"),
                total_amount=Decimal(amount),
                status=status,
            )
            for status, amount in (
                ("pending", "1000"),
                ("paid_escrow", "20000"),
                ("shipped", "300"),
                ("disputed", "4000"),
                ("completed", "500000"),
                ("refunded", "600000"),
            )
        }
        cls.dispute = Dispute.objects.create(
            order=cls.orders["disputed"], reason="damaged", description="Écran cassé"
        )
        cls.payout = Payout.objects.create(
            order=cls.orders["completed"],
            kind="seller",
            beneficiary=cls.superuser,
            amount=Decimal("500000"),
            idempotency_key=f"release:{cls.orders['completed'].id}",
            status="failed",
        )
        cls.delivery = Delivery.objects.create(order=cls.orders["shipped"])
        cls.job = JobOffer.objects.create(
            recruiter=cls.superuser,
            title="Livreur",
            company_name="Senta'a",
            description="d",
        )
        cls.application = JobApplication.objects.create(
            job=cls.job, applicant=cls.buyer, message="m"
        )

    def setUp(self):
        cache.clear()

    def grant(self, *codenames):
        self.staff.user_permissions.add(
            *Permission.objects.filter(codename__in=codenames)
        )

    def get_dashboard(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        return response

    def sidebar_links(self, response):
        return {
            str(item["link"])
            for group in response.context["sidebar_navigation"]
            for item in group["items"]
        }


class DashboardTests(AdminTestData):
    def test_figures(self):
        dashboard = self.get_dashboard(self.superuser).context["dashboard"]

        self.assertEqual([kpi["value"] for kpi in dashboard["kpis"]], [6, 1, 2, 1])
        # Payées + litige ; ni l'attente, ni le terminé, ni le remboursé.
        self.assertEqual(dashboard["held"]["amount"], format_money(Decimal("24300")))
        self.assertEqual(dashboard["held"]["count"], 3)
        self.assertEqual(
            [item["title"] for item in dashboard["todo"]],
            ["Reversements bloqués", "Commandes en litige", "Candidatures coursier"],
        )
        self.assertEqual(dashboard["activity"]["total"], 6)
        self.assertEqual(len(dashboard["activity"]["bars"]), 7)
        self.assertEqual(dashboard["activity"]["bars"][-1]["count"], 6)

    def test_every_dashboard_link_is_a_valid_admin_page(self):
        dashboard = self.get_dashboard(self.superuser).context["dashboard"]
        urls = [kpi["url"] for kpi in dashboard["kpis"]]
        urls += [item["url"] for item in dashboard["todo"]]
        urls += [row["url"] for row in dashboard["listings"] + dashboard["deliveries"]]
        urls += [
            dashboard[key]
            for key in (
                "orders_url",
                "listings_url",
                "deliveries_url",
                "add_listing_url",
            )
        ]
        urls.append(dashboard["held"]["url"])

        for url in urls:
            with self.subTest(url=url):
                # Un filtre refusé par l'admin redirige vers `?e=1` (302).
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_staff_without_permission_sees_no_data(self):
        response = self.get_dashboard(self.staff)

        self.assertEqual(response.context["dashboard"], {"todo": []})
        self.assertNotContains(response, "Annonce confidentielle")
        self.assertNotContains(response, "Fonds en séquestre")
        self.assertNotContains(response, self.delivery.tracking_number)
        self.assertEqual(self.sidebar_links(response), {reverse("admin:index")})

    def test_staff_only_sees_what_their_permissions_allow(self):
        self.grant("view_listing")

        response = self.get_dashboard(self.staff)

        dashboard = response.context["dashboard"]
        self.assertContains(response, "Annonce confidentielle")
        self.assertNotIn("add_listing_url", dashboard)
        self.assertNotIn("held", dashboard)
        self.assertNotIn("kpis", dashboard)
        self.assertNotIn("deliveries", dashboard)
        self.assertEqual(
            self.sidebar_links(response),
            {
                reverse("admin:index"),
                reverse("admin:marketplace_listing_changelist"),
            },
        )

    def test_dashboard_is_closed_to_non_staff(self):
        for user in (None, self.buyer):
            with self.subTest(user=user):
                if user:
                    self.client.force_login(user)
                response = self.client.get(reverse("admin:index"))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse("admin:login"), response.url)

    def test_search_does_not_leak_records_without_permission(self):
        url = reverse("admin:search") + "?extended=1&s=confidentielle"

        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get(url), "Annonce confidentielle")

        self.client.force_login(self.superuser)
        self.assertContains(self.client.get(url), "Annonce confidentielle")

    def test_format_money_keeps_cents_only_when_needed(self):
        self.assertEqual(format_money(Decimal("1234567.00")), "1 234 567 FCFA")
        self.assertEqual(format_money(Decimal("10.50")), "10,50 FCFA")
        self.assertEqual(format_money(None), "0 FCFA")


class AdminScreensTests(AdminTestData):
    def test_sidebar_covers_every_registered_model(self):
        listed = {
            label.lower() for _, _, items in SIDEBAR_GROUPS for *_, label in items
        }
        registered = {model._meta.label_lower for model in admin.site._registry}

        self.assertEqual(listed, registered)

    def test_every_list_and_add_page_renders(self):
        self.client.force_login(self.superuser)
        for model, model_admin in admin.site._registry.items():
            prefix = f"admin:{model._meta.app_label}_{model._meta.model_name}"
            with self.subTest(model=model._meta.label):
                response = self.client.get(reverse(f"{prefix}_changelist"))
                self.assertEqual(response.status_code, 200)
                request = response.wsgi_request
                if model_admin.has_add_permission(request):
                    response = self.client.get(reverse(f"{prefix}_add"))
                    self.assertEqual(response.status_code, 200)

    def test_every_status_choice_has_a_badge(self):
        # Un choix absent de la table `label` s'affiche avec son code brut (« NONE »).
        for model, model_admin in admin.site._registry.items():
            for column in model_admin.list_display:
                method = getattr(model_admin, str(column), None)
                badges = getattr(method, "label", None)
                if not isinstance(badges, dict):
                    continue
                field = model._meta.get_field(method.admin_order_field)
                with self.subTest(model=model._meta.label, column=column):
                    self.assertEqual(
                        {key for key, _ in field.choices} - set(badges), set()
                    )

    def test_list_pages_load_the_view_switcher(self):
        self.client.force_login(self.superuser)

        response = self.client.get(reverse("admin:escrow_order_changelist"))

        self.assertContains(response, "js/sentaa_views.js")
        # Accroches dont dépend le script : à revérifier si Unfold change de version.
        for hook in ('id="changelist"', 'id="changelist-form"', 'id="result_list"'):
            self.assertContains(response, hook)
        self.assertContains(response, "data-label=")

    def test_change_pages_render(self):
        self.client.force_login(self.superuser)
        for obj in (
            self.superuser,
            self.listing,
            self.category,
            self.orders["pending"],
            self.payout,
            self.delivery,
            self.job,
            self.application,
            self.dispute,
        ):
            meta = obj._meta
            with self.subTest(model=meta.label):
                url = reverse(
                    f"admin:{meta.app_label}_{meta.model_name}_change", args=[obj.pk]
                )
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_user_can_be_created_from_the_admin(self):
        self.client.force_login(self.superuser)

        response = self.client.post(
            reverse("admin:users_user_add"),
            {
                "phone_number": "+237670000009",
                "first_name": "Nina",
                "last_name": "New",
                "password1": "motdepasse-solide-9",
                "password2": "motdepasse-solide-9",
            },
        )

        self.assertEqual(response.status_code, 302)
        user = User.objects.get(phone_number="+237670000009")
        self.assertTrue(user.check_password("motdepasse-solide-9"))
        self.assertFalse(user.is_staff)

    def test_theme_switch_is_offered_before_and_after_login(self):
        login_page = self.client.get(reverse("admin:login"))
        self.client.force_login(self.superuser)
        dashboard = self.client.get(reverse("admin:index"))

        for response in (login_page, dashboard):
            self.assertContains(response, 'data-theme-choice="dark"')

    def test_login_with_phone_number(self):
        login_url = reverse("admin:login")
        self.assertEqual(self.client.get(login_url).status_code, 200)

        # Sans `?next=`, comme un accès direct à la page de connexion.
        response = self.client.post(
            login_url,
            {"username": "+237670000001", "password": "motdepasse-solide-1"},
        )

        self.assertRedirects(response, reverse("admin:index"))
