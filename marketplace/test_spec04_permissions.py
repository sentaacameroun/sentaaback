"""SPEC-04 lot 2 — annonces et négociation (R-39, R-40, R-41, R-43)."""

import threading
import time
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.db import IntegrityError
from django.db import transaction
from django.test import TransactionTestCase
from rest_framework.test import APIClient
from rest_framework.test import APITestCase

from companies.models import CompanyProfile
from escrow.models import Order
from marketplace.models import Category
from marketplace.models import Listing
from marketplace.models import Offer
from users.models import User


class MarketplaceData:
    def setUp(self):
        self.seller, self.buyer, self.other = (
            User.objects.create_user(
                phone_number=f"+23769300000{i}", first_name=f"U{i}", last_name="T"
            )
            for i in range(3)
        )
        self.category = Category.objects.create(name="Test", slug="test")
        self.listing = self.make_listing()
        self.url = f"/api/listings/{self.listing.id}/"

    def make_listing(self, **fields):
        return Listing.objects.create(
            seller=self.seller,
            title="Objet",
            description="d",
            price=1000,
            category=self.category,
            **fields,
        )

    def make_order(self, **fields):
        return Order.objects.create(
            buyer=self.buyer,
            listing=self.listing,
            item_price=Decimal("1000"),
            service_fee=Decimal("30"),
            total_amount=Decimal("1530"),
            **fields,
        )

    def make_offer(self, **fields):
        return Offer.objects.create(
            **{
                "listing": self.listing,
                "buyer": self.buyer,
                "last_offered_by": self.buyer,
                "proposed_price": 800,
                **fields,
            }
        )

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client


class ListingRemovalTests(MarketplaceData, APITestCase):
    """R-39, R-40 : supprimer, archiver, retrouver ses annonces."""

    def test_deleting_a_listing_with_orders_archives_it(self):
        order = self.make_order(status="completed")

        response = self.client_for(self.seller).delete(self.url)

        self.assertEqual(response.status_code, 204)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "archived")
        order.refresh_from_db()
        self.assertEqual(order.listing, self.listing)

    def test_deleting_a_listing_without_orders_removes_it(self):
        self.make_offer()
        response = self.client_for(self.seller).delete(self.url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Listing.objects.exists())

    def test_seller_can_delete_a_sold_listing(self):
        Listing.objects.update(status="sold", quantity=0)
        response = self.client_for(self.seller).delete(self.url)
        self.assertEqual(response.status_code, 204)

    def test_owner_archives_a_listing(self):
        response = self.client_for(self.seller).post(f"{self.url}archive/")

        self.assertEqual(
            (response.status_code, response.data["status"]), (200, "archived")
        )
        self.assertEqual(self.client_for(self.other).get(self.url).status_code, 404)

    def test_nobody_else_can_archive_a_listing(self):
        response = self.client_for(self.other).post(f"{self.url}archive/")
        self.assertEqual(response.status_code, 403)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "active")

    def test_owner_still_sees_and_edits_an_archived_listing(self):
        Listing.objects.update(status="archived")
        client = self.client_for(self.seller)

        self.assertEqual(client.get(self.url).status_code, 200)
        self.assertEqual(client.patch(self.url, {"title": "V2"}).status_code, 200)

    def listed(self, user, query):
        response = self.client_for(user).get(f"/api/listings/{query}")
        self.assertEqual(response.status_code, 200)
        return {item["id"] for item in response.data["results"]}

    def test_archived_listings_are_listed_only_to_their_seller_on_request(self):
        archived = str(self.make_listing(status="archived").id)
        mine = f"?seller={self.seller.id}"

        self.assertEqual(
            self.listed(self.seller, f"{mine}&status=archived"), {archived}
        )
        # Une annonce supprimée (donc archivée) disparaît de la liste habituelle.
        self.assertEqual(self.listed(self.seller, mine), {str(self.listing.id)})
        self.assertEqual(self.listed(self.other, f"{mine}&status=archived"), set())


class ListingCompanyTests(MarketplaceData, APITestCase):
    """Même faille que R-32 : le badge vérifié d'une entreprise n'est pas à prendre."""

    def setUp(self):
        super().setUp()
        self.foreign = CompanyProfile.objects.create(
            owner=self.other, name="Marque Connue", is_verified=True
        )
        self.own = CompanyProfile.objects.create(owner=self.seller, name="La mienne")

    def create(self, **fields):
        return self.client_for(self.seller).post(
            "/api/listings/",
            {
                "title": "Sac",
                "description": "d",
                "price": "5000",
                "category": self.category.id,
                **fields,
            },
        )

    def test_listing_cannot_use_someone_elses_company(self):
        self.assertEqual(self.create(company=self.foreign.id).status_code, 400)
        response = self.client_for(self.seller).patch(
            self.url, {"company": self.foreign.id}
        )
        self.assertEqual(response.status_code, 400)
        self.listing.refresh_from_db()
        self.assertIsNone(self.listing.company)

    def test_listing_can_use_own_company_or_none(self):
        response = self.create(company=self.own.id)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.create().status_code, 201)

    def test_price_must_be_a_whole_amount(self):
        self.assertEqual(self.create(price="1000.50").status_code, 400)
        self.assertEqual(self.create(price="0").status_code, 400)


class NegotiationTests(MarketplaceData, APITestCase):
    """R-41, R-43."""

    def propose(self, price="700"):
        return self.client_for(self.buyer).post(
            "/api/offers/", {"listing": self.listing.id, "proposed_price": price}
        )

    def test_buyer_can_negotiate_again_after_a_refusal(self):
        self.make_offer(status="rejected")
        response = self.propose()
        self.assertEqual(response.status_code, 201, response.data)

    def test_buyer_can_negotiate_again_after_an_accepted_offer(self):
        # Une offre acceptée ne sert qu'à une commande (SPEC-01, décision 8).
        self.make_offer(status="accepted")
        self.assertEqual(self.propose().status_code, 201)

    def test_only_one_open_offer_per_buyer_and_listing(self):
        for status in ("pending", "countered"):
            Offer.objects.all().delete()
            self.make_offer(status=status)
            with self.subTest(status=status):
                self.assertEqual(self.propose().status_code, 400)
                self.assertEqual(Offer.objects.count(), 1)

    def test_other_buyers_are_not_affected(self):
        self.make_offer(buyer=self.other, last_offered_by=self.other)
        self.assertEqual(self.propose().status_code, 201)

    def test_database_refuses_a_second_open_offer(self):
        self.make_offer()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_offer(status="countered")

    def test_counter_requires_a_valid_price(self):
        offer = self.make_offer()
        client = self.client_for(self.seller)
        for body in ({}, *({"proposed_price": p} for p in ("0", "-5", "900.50"))):
            with self.subTest(body=body):
                response = client.post(f"/api/offers/{offer.id}/counter/", body)
                self.assertEqual(response.status_code, 400)
                self.assertIn("proposed_price", response.data)
        offer.refresh_from_db()
        self.assertEqual((offer.status, offer.proposed_price), ("pending", 800))

    def test_offer_requires_a_valid_price(self):
        for price in ("0", "700.50"):
            with self.subTest(price=price):
                self.assertEqual(self.propose(price).status_code, 400)

    def test_third_party_cannot_answer(self):
        offer = self.make_offer()
        response = self.client_for(self.other).post(f"/api/offers/{offer.id}/accept/")
        self.assertEqual(response.status_code, 404)


class NegotiationRaceTests(MarketplaceData, TransactionTestCase):
    def test_simultaneous_accept_and_reject_keep_a_single_answer(self):
        offer = self.make_offer()
        save = Offer.save
        barrier = threading.Barrier(2, timeout=10)
        statuses = {}

        def slow_save(instance, *args, **kwargs):
            # L'autre réponse a le temps de lire l'offre encore ouverte : sans verrou, les
            # deux réponses passent et la dernière écrase la première.
            time.sleep(0.5)
            return save(instance, *args, **kwargs)

        def answer(action):
            try:
                barrier.wait()
                response = self.client_for(self.seller).post(
                    f"/api/offers/{offer.id}/{action}/"
                )
                statuses[action] = response.status_code
            finally:
                connection.close()

        with (
            patch.object(Offer, "save", slow_save),
            patch("marketplace.views.send_push_notification_task.delay"),
        ):
            threads = [
                threading.Thread(target=answer, args=(action,))
                for action in ("accept", "reject")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(sorted(statuses.values()), [200, 400])
        offer.refresh_from_db()
        winner = next(action for action, code in statuses.items() if code == 200)
        self.assertEqual(offer.status, f"{winner}ed")
