from decimal import Decimal
from unittest.mock import Mock
from unittest.mock import patch

from channels.db import database_sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib import admin
from django.test import override_settings
from django.test import TestCase
from django.test import TransactionTestCase
from django.urls import re_path
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from .consumers import CourierDispatchConsumer
from .models import Delivery
from .services import notify_nearby_couriers
from chat.middleware import JWTAuthMiddleware
from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.services.delivery_hooks import on_order_paid
from escrow.services.providers import ProviderResult
from escrow.services.providers import STATUS_PENDING
from marketplace.models import Category
from marketplace.models import Listing
from users.models import User


@override_settings(PAYMENT_PROVIDER="notchpay")
class LogisticsTests(APITestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(
            phone_number="+237611100000", first_name="Acheteur", last_name="Test"
        )
        self.seller = User.objects.create_user(
            phone_number="+237622100000",
            first_name="Vendeur",
            last_name="Test",
            latitude=Decimal("4.051056"),
            longitude=Decimal("9.767869"),
        )
        self.courier = User.objects.create_user(
            phone_number="+237633100000",
            first_name="Coursier",
            last_name="Test",
            is_courier=True,
        )
        self.other_courier = User.objects.create_user(
            phone_number="+237644100000",
            first_name="AutreCoursier",
            last_name="Test",
            is_courier=True,
        )
        self.staff = User.objects.create_user(
            phone_number="+237655100000",
            first_name="Staff",
            last_name="Test",
            is_staff=True,
        )
        self.cat = Category.objects.create(name="Test", slug="test")
        self.listing = Listing.objects.create(
            seller=self.seller,
            title="Objet",
            description="desc",
            price=1000,
            category=self.cat,
        )
        self.order = Order.objects.create(
            buyer=self.buyer,
            listing=self.listing,
            item_price=1000,
            service_fee=30,
            total_amount=1030,
            status="paid_escrow",
            destination_latitude=Decimal("4.061536"),
            destination_longitude=Decimal("9.786060"),
        )

    def _assign_and_advance_to(self, delivery, target_status):
        client = APIClient()
        client.force_authenticate(user=self.staff)
        client.post(
            f"/api/deliveries/{delivery.id}/assign/", {"courier": self.courier.id}
        )
        delivery.refresh_from_db()

        client.force_authenticate(user=self.courier)
        order = ["picked_up", "in_transit", "delivered"]
        for status in order:
            client.post(
                f"/api/deliveries/{delivery.id}/update-status/", {"status": status}
            )
            delivery.refresh_from_db()
            if status == target_status:
                break
        return delivery

    def test_delivery_auto_created_on_order_paid(self):
        on_order_paid(self.order)
        delivery = Delivery.objects.get(order=self.order)
        self.assertEqual(delivery.status, "pending_assignment")
        self.assertIsNone(delivery.courier)
        self.assertEqual(delivery.destination_latitude, self.order.destination_latitude)
        self.assertEqual(delivery.pickup_latitude, self.seller.latitude)

    def test_buyer_and_seller_can_view_delivery_stranger_cannot(self):
        delivery = Delivery.objects.create(order=self.order)
        stranger = User.objects.create_user(
            phone_number="+237666100000", first_name="X", last_name="Y"
        )

        client = APIClient()
        client.force_authenticate(user=self.buyer)
        self.assertEqual(client.get(f"/api/deliveries/{delivery.id}/").status_code, 200)

        client.force_authenticate(user=self.seller)
        self.assertEqual(client.get(f"/api/deliveries/{delivery.id}/").status_code, 200)

        client.force_authenticate(user=stranger)
        self.assertEqual(client.get(f"/api/deliveries/{delivery.id}/").status_code, 404)

    def test_assign_is_staff_only(self):
        delivery = Delivery.objects.create(order=self.order)
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        response = client.post(
            f"/api/deliveries/{delivery.id}/assign/", {"courier": self.courier.id}
        )
        self.assertEqual(response.status_code, 403)

    def test_courier_cannot_update_others_delivery(self):
        # Le queryset scope déjà les deliveries visibles par utilisateur : un coursier non
        # assigné ne voit même pas la ressource (404), ce qui évite de confirmer son existence.
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        client = APIClient()
        client.force_authenticate(user=self.other_courier)
        response = client.post(
            f"/api/deliveries/{delivery.id}/update-status/", {"status": "picked_up"}
        )
        self.assertEqual(response.status_code, 404)

    def test_invalid_status_transition_rejected(self):
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        client = APIClient()
        client.force_authenticate(user=self.courier)
        response = client.post(
            f"/api/deliveries/{delivery.id}/update-status/", {"status": "delivered"}
        )
        self.assertEqual(response.status_code, 400)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, "assigned")

    def test_pickup_transition_marks_order_shipped(self):
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        client = APIClient()
        client.force_authenticate(user=self.courier)
        response = client.post(
            f"/api/deliveries/{delivery.id}/update-status/", {"status": "picked_up"}
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "shipped")

    def test_update_location_only_while_in_transit(self):
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        client = APIClient()
        client.force_authenticate(user=self.courier)

        response = client.post(
            f"/api/deliveries/{delivery.id}/update-location/",
            {"latitude": "4.05", "longitude": "9.70"},
        )
        self.assertEqual(response.status_code, 400)

        delivery = self._assign_and_advance_to(delivery, "in_transit")
        response = client.post(
            f"/api/deliveries/{delivery.id}/update-location/",
            {"latitude": "4.05", "longitude": "9.70"},
        )
        self.assertEqual(response.status_code, 200)
        delivery.refresh_from_db()
        self.assertEqual(delivery.courier_latitude, Decimal("4.050000"))

    def test_claim_is_atomic_only_one_courier_wins(self):
        delivery = Delivery.objects.create(
            order=self.order
        )  # pending_assignment, sans courier
        client1 = APIClient()
        client1.force_authenticate(user=self.courier)
        client2 = APIClient()
        client2.force_authenticate(user=self.other_courier)

        response1 = client1.post(f"/api/deliveries/{delivery.id}/claim/")
        response2 = client2.post(f"/api/deliveries/{delivery.id}/claim/")

        self.assertEqual(response1.status_code, 200)
        self.assertEqual(response2.status_code, 409)
        delivery.refresh_from_db()
        self.assertEqual(delivery.courier, self.courier)
        self.assertEqual(delivery.status, "assigned")

    def test_claim_requires_courier_role(self):
        delivery = Delivery.objects.create(order=self.order)
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        response = client.post(f"/api/deliveries/{delivery.id}/claim/")
        self.assertEqual(response.status_code, 403)

    def test_claim_fails_once_already_assigned(self):
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        client = APIClient()
        client.force_authenticate(user=self.other_courier)
        response = client.post(f"/api/deliveries/{delivery.id}/claim/")
        self.assertEqual(response.status_code, 409)

    @patch("logistics.views.send_push_notification_task.delay")
    def test_claim_notifies_buyer(self, mock_delay):
        # BE-PUSH-2 : l'acheteur est notifié qu'un livreur a pris en charge sa commande.
        delivery = Delivery.objects.create(order=self.order)
        client = APIClient()
        client.force_authenticate(user=self.courier)

        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(f"/api/deliveries/{delivery.id}/claim/")

        self.assertEqual(response.status_code, 200)
        mock_delay.assert_called_once_with(
            user_id=self.buyer.id,
            title="Livreur en route",
            body="Un livreur a pris en charge ta commande",
            data={"type": "order", "id": str(self.order.id)},
        )

    @patch("logistics.views.send_push_notification_task.delay")
    def test_claim_conflict_does_not_notify(self, mock_delay):
        # Cas concurrent : le perdant du claim (409) ne doit déclencher aucune notification.
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        client = APIClient()
        client.force_authenticate(user=self.other_courier)

        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(f"/api/deliveries/{delivery.id}/claim/")

        self.assertEqual(response.status_code, 409)
        mock_delay.assert_not_called()

    def _advance_to_in_transit(self, delivery):
        client = APIClient()
        client.force_authenticate(user=self.courier)
        client.post(
            f"/api/deliveries/{delivery.id}/update-status/", {"status": "picked_up"}
        )
        client.post(
            f"/api/deliveries/{delivery.id}/update-status/", {"status": "in_transit"}
        )
        delivery.refresh_from_db()
        return delivery

    @patch("escrow.services.providers.notchpay.NotchPayClient.initialize_transfer")
    def test_confirm_delivery_marks_delivered_and_pays_courier_only(
        self, mock_transfer
    ):
        # Flux PR 3 côté coursier : la saisie du code fait passer la commande
        # shipped → delivered et paie le coursier, mais NE libère PAS les fonds au vendeur
        # (seule la confirmation acheteur le fait). Correctif du double reversement
        # (BLOQUANT #1) : le coursier ne clôture plus la commande.
        mock_transfer.return_value = ProviderResult(
            provider_reference="courier-ref",
            status=STATUS_PENDING,
            raw={"transaction": {"reference": "courier-ref"}},
        )
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        code = delivery.confirmation_code
        self._advance_to_in_transit(delivery)

        client = APIClient()
        client.force_authenticate(user=self.courier)
        response = client.post(
            f"/api/deliveries/{delivery.id}/confirm-delivery/", {"code": code}
        )
        self.assertEqual(response.status_code, 200)

        delivery.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(delivery.status, "delivered")
        # La commande est `delivered`, PAS `completed` : les fonds vendeur restent bloqués.
        self.assertEqual(self.order.status, "delivered")
        self.assertTrue(
            PaymentTransaction.objects.filter(
                order=self.order, transaction_type="courier_payout"
            ).exists()
        )
        self.assertFalse(
            PaymentTransaction.objects.filter(
                order=self.order, transaction_type="withdraw"
            ).exists()
        )

    @patch("escrow.services.providers.notchpay.NotchPayClient.initialize_transfer")
    def test_two_step_closure_courier_then_buyer_releases_once(self, mock_transfer):
        # Bout-en-bout : le coursier livre (delivered) puis l'acheteur confirme (completed +
        # un seul virement vendeur). Vérifie qu'un unique reversement `withdraw` est créé —
        # les deux chemins ne libèrent plus les fonds chacun de leur côté.
        # Références distinctes par appel : le payout coursier et le reversement vendeur
        # créent chacun une PaymentTransaction dont l'external_ref est unique.
        mock_transfer.side_effect = [
            ProviderResult(
                provider_reference="courier-ref",
                status=STATUS_PENDING,
                raw={"transaction": {"reference": "courier-ref"}},
            ),
            ProviderResult(
                provider_reference="seller-ref",
                status=STATUS_PENDING,
                raw={"transaction": {"reference": "seller-ref"}},
            ),
        ]
        delivery = Delivery.objects.create(
            order=self.order, courier=self.courier, status="assigned"
        )
        code = delivery.confirmation_code
        self._advance_to_in_transit(delivery)

        courier_client = APIClient()
        courier_client.force_authenticate(user=self.courier)
        courier_client.post(
            f"/api/deliveries/{delivery.id}/confirm-delivery/", {"code": code}
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "delivered")

        buyer_client = APIClient()
        buyer_client.force_authenticate(user=self.buyer)
        response = buyer_client.post(f"/api/orders/{self.order.id}/confirm_reception/")
        self.assertEqual(response.status_code, 200)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "completed")
        self.assertEqual(
            PaymentTransaction.objects.filter(
                order=self.order, transaction_type="withdraw"
            ).count(),
            1,
        )


class CourierDispatchTests(TransactionTestCase):
    def setUp(self):
        self.seller = User.objects.create_user(
            phone_number="+237622100010",
            first_name="Vendeur",
            last_name="Test",
            latitude=Decimal("4.051056"),
            longitude=Decimal("9.767869"),  # Douala
        )
        self.near_courier = User.objects.create_user(
            phone_number="+237677100010",
            first_name="Near",
            last_name="T",
            is_courier=True,
            is_available=True,
            latitude=Decimal("4.052000"),
            longitude=Decimal("9.768000"),
        )
        self.far_courier = User.objects.create_user(
            phone_number="+237677100011",
            first_name="Far",
            last_name="T",
            is_courier=True,
            is_available=True,
            latitude=Decimal("5.952700"),
            longitude=Decimal("10.146300"),  # Yaoundé
        )
        self.offline_courier = User.objects.create_user(
            phone_number="+237677100012",
            first_name="Offline",
            last_name="T",
            is_courier=True,
            is_available=False,
            latitude=Decimal("4.052000"),
            longitude=Decimal("9.768000"),
        )
        buyer = User.objects.create_user(
            phone_number="+237611100010", first_name="A", last_name="T"
        )
        cat = Category.objects.create(name="Test", slug="test-dispatch")
        listing = Listing.objects.create(
            seller=self.seller, title="Objet", description="d", price=1000, category=cat
        )
        self.order = Order.objects.create(
            buyer=buyer,
            listing=listing,
            item_price=1000,
            service_fee=30,
            total_amount=1030,
            destination_latitude=Decimal("4.06"),
            destination_longitude=Decimal("9.78"),
        )
        self.delivery = Delivery.objects.create(
            order=self.order,
            pickup_latitude=self.seller.latitude,
            pickup_longitude=self.seller.longitude,
        )

    def _app(self):
        router = URLRouter(
            [
                re_path(r"^ws/courier/dispatch/$", CourierDispatchConsumer.as_asgi()),
            ]
        )
        return JWTAuthMiddleware(router)

    @database_sync_to_async
    def _token(self, user):
        return str(RefreshToken.for_user(user).access_token)

    async def test_only_nearby_available_courier_is_notified(self):
        token = await self._token(self.near_courier)
        token1 = await self._token(self.far_courier)
        token2 = await self._token(self.offline_courier)
        near_comm = WebsocketCommunicator(
            self._app(), f"/ws/courier/dispatch/?token={token}"
        )
        far_comm = WebsocketCommunicator(
            self._app(), f"/ws/courier/dispatch/?token={token1}"
        )
        offline_comm = WebsocketCommunicator(
            self._app(),
            f"/ws/courier/dispatch/?token={token2}",
        )
        self.assertTrue((await near_comm.connect())[0])
        self.assertTrue((await far_comm.connect())[0])
        self.assertTrue((await offline_comm.connect())[0])

        from channels.db import database_sync_to_async

        await database_sync_to_async(notify_nearby_couriers)(
            self.delivery, radius_km=5, limit=5
        )

        event = await near_comm.receive_json_from()
        self.assertEqual(event["id"], str(self.delivery.id))

        # far/offline ne doivent rien recevoir : receive_nothing() renvoie True si rien n'arrive.
        self.assertTrue(await far_comm.receive_nothing())
        self.assertTrue(await offline_comm.receive_nothing())

        await near_comm.disconnect()
        await far_comm.disconnect()
        await offline_comm.disconnect()

    async def test_non_courier_connection_rejected(self):
        from channels.db import database_sync_to_async

        stranger = await database_sync_to_async(User.objects.create_user)(
            phone_number="+237611100099", first_name="S", last_name="T"
        )
        token = await self._token(stranger)
        comm = WebsocketCommunicator(
            self._app(), f"/ws/courier/dispatch/?token={token}"
        )
        connected, _ = await comm.connect()
        self.assertFalse(connected)


class DeliveryAdminIntegrityTests(TestCase):
    """L'admin ne peut pas réécrire l'état d'une livraison (qui pilote des paiements)."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            "+237699100001", "motdepasse-solide-1", first_name="A", last_name="Root"
        )
        self.courier = User.objects.create_user(
            "+237699100002", first_name="C", last_name="One", is_courier=True
        )
        self.other_courier = User.objects.create_user(
            "+237699100003", first_name="C", last_name="Two", is_courier=True
        )
        self.client.force_login(self.admin)
        category = Category.objects.create(name="Cat", slug="cat")
        listing = Listing.objects.create(
            seller=self.admin,
            category=category,
            title="Annonce",
            description="d",
            price=Decimal("1000"),
        )
        order = Order.objects.create(
            buyer=self.admin,
            listing=listing,
            item_price=Decimal("1000"),
            service_fee=Decimal("50"),
            total_amount=Decimal("1050"),
            status="shipped",
        )
        self.delivery = Delivery.objects.create(
            order=order, courier=self.courier, status="in_transit"
        )

    def test_status_courier_and_code_are_read_only(self):
        code = self.delivery.confirmation_code

        response = self.client.post(
            reverse("admin:logistics_delivery_change", args=[self.delivery.pk]),
            {
                "order": str(self.delivery.order_id),
                "courier": str(self.other_courier.pk),
                "status": "delivered",
                "tracking_number": self.delivery.tracking_number,
                "confirmation_code": "999999" if code != "999999" else "111111",
                "confirmation_attempts": "0",
                "notes": "Client absent le matin",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.status, "in_transit")
        self.assertEqual(self.delivery.courier, self.courier)
        self.assertEqual(self.delivery.confirmation_code, code)
        # Les informations sans effet sur l'argent restent modifiables.
        self.assertEqual(self.delivery.notes, "Client absent le matin")

    def test_delivery_cannot_be_deleted_or_created_by_hand(self):
        # Supprimer puis recréer une livraison changerait la clé d'idempotence du coursier.
        url = reverse("admin:logistics_delivery_delete", args=[self.delivery.pk])
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403)
        self.assertTrue(Delivery.objects.filter(pk=self.delivery.pk).exists())
        self.assertEqual(
            self.client.get(reverse("admin:logistics_delivery_add")).status_code, 403
        )

    def test_saving_does_not_overwrite_a_concurrent_status_change(self):
        stale = Delivery.objects.get(pk=self.delivery.pk)
        # Le coursier confirme la livraison pendant que l'admin enregistre une note.
        Delivery.objects.filter(pk=stale.pk).update(status="delivered")
        stale.notes = "Note"

        admin.site._registry[Delivery].save_model(
            None, stale, Mock(changed_data=["notes"]), change=True
        )

        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.status, "delivered")
        self.assertEqual(self.delivery.notes, "Note")
