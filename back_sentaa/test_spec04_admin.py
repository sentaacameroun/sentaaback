"""SPEC-04 lot 2 — durcissement de l'admin (R-44)."""

from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.db.models import ProtectedError
from django.urls import reverse
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from back_sentaa.tests import AdminTestData
from marketplace.models import Listing
from marketplace.models import Offer
from users.models import User


class AdminHardeningTests(AdminTestData):
    def change_url(self, obj):
        meta = obj._meta
        return reverse(
            f"admin:{meta.app_label}_{meta.model_name}_change", args=[obj.pk]
        )

    def editable_fields(self, obj):
        response = self.client.get(self.change_url(obj))
        self.assertEqual(response.status_code, 200)
        return set(response.context["adminform"].form.fields)

    def test_seller_of_a_listing_cannot_be_changed(self):
        # Le vendeur de l'annonce est le bénéficiaire du reversement.
        self.client.force_login(self.superuser)

        fields = self.editable_fields(self.listing)

        self.assertIn("title", fields)
        self.assertNotIn("seller", fields)

    def test_seller_is_still_chosen_when_adding_a_listing(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:marketplace_listing_add"))
        self.assertIn("seller", response.context["adminform"].form.fields)

    def test_offer_status_is_read_only(self):
        offer = Offer.objects.create(
            listing=self.listing,
            buyer=self.buyer,
            last_offered_by=self.buyer,
            proposed_price=800,
        )
        self.client.force_login(self.superuser)
        self.assertNotIn("status", self.editable_fields(offer))

    def test_groups_and_tokens_are_reserved_to_superusers(self):
        RefreshToken.for_user(self.buyer)
        models = ("group", "outstandingtoken", "blacklistedtoken")
        self.staff.user_permissions.add(
            *Permission.objects.filter(content_type__model__in=models)
        )
        screens = [
            reverse(f"admin:{name}_changelist")
            for name in (
                "auth_group",
                "token_blacklist_outstandingtoken",
                "token_blacklist_blacklistedtoken",
            )
        ]
        pages = [
            *screens,
            reverse("admin:auth_group_add"),
            self.change_url(Group.objects.create(name="Support")),
            self.change_url(OutstandingToken.objects.get()),
        ]

        self.client.force_login(self.staff)
        for page in pages:
            with self.subTest(page=page, user="staff"):
                self.assertEqual(self.client.get(page).status_code, 403)
        links = self.sidebar_links(self.get_dashboard(self.staff))
        self.assertTrue(links.isdisjoint(screens))

        self.client.force_login(self.superuser)
        for page in pages:
            with self.subTest(page=page, user="superuser"):
                self.assertEqual(self.client.get(page).status_code, 200)

    def test_refresh_token_is_never_displayed(self):
        token = str(RefreshToken.for_user(self.buyer))
        outstanding = OutstandingToken.objects.get()
        self.client.force_login(self.superuser)

        response = self.client.get(self.change_url(outstanding))

        self.assertContains(response, outstanding.jti)
        self.assertNotContains(response, token)

    def test_staff_cannot_make_themselves_a_courier(self):
        self.grant("view_user", "change_user")
        self.client.force_login(self.staff)
        courier_fields = {"is_courier", "courier_application_status"}

        self.assertTrue(courier_fields.isdisjoint(self.editable_fields(self.staff)))
        # Le reste de sa fiche, et l'approbation des autres, ne changent pas.
        self.assertIn("first_name", self.editable_fields(self.staff))
        self.assertLessEqual(courier_fields, self.editable_fields(self.buyer))

    def test_courier_with_a_delivery_cannot_be_deleted(self):
        courier, previous = (
            User.objects.create_user(
                f"+23767000001{i}", first_name="C", last_name="C", is_courier=True
            )
            for i in range(2)
        )
        self.delivery.courier = courier
        self.delivery.previous_courier = previous
        self.delivery.save()

        for user in (courier, previous):
            with self.assertRaises(ProtectedError):
                user.delete()

        self.client.force_login(self.superuser)
        url = reverse("admin:users_user_delete", args=[courier.pk])
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 200)
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.courier, courier)

    def test_listing_title_can_still_be_saved(self):
        # Garde-fou : un champ rendu en lecture seule ne bloque pas l'enregistrement.
        self.client.force_login(self.superuser)
        page = self.client.get(self.change_url(self.listing))
        form = page.context["adminform"].form
        data = {name: form[name].value() for name in form.fields if form[name].value()}
        data.update(
            {
                "title": "Nouveau titre",
                "images-TOTAL_FORMS": 0,
                "images-INITIAL_FORMS": 0,
            }
        )

        response = self.client.post(self.change_url(self.listing), data)

        self.assertEqual(response.status_code, 302)
        listing = Listing.objects.get(pk=self.listing.pk)
        self.assertEqual(
            (listing.title, listing.seller), ("Nouveau titre", self.superuser)
        )
