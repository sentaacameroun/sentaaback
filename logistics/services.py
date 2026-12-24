import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

from logistics.geo import haversine_km
from logistics.models import Delivery

logger = logging.getLogger(__name__)


def create_delivery_for_order(order):
    """
    Crée la livraison dans la transaction de l'appelant (donnée en base, rien d'externe),
    puis planifie le dispatch des coursiers APRÈS commit, en tâche Celery (SPEC-03, R-26).
    Avant, `notify_nearby_couriers` (channel layer Redis) tournait dans la transaction du
    webhook de paiement : une panne Redis annulait le crédit de la commande.

    `robust=True` : si la tâche ne peut même pas être mise en file (broker Redis en panne),
    l'erreur est loggée au lieu de remonter au webhook, dont le crédit est déjà commité.
    """
    seller = order.listing.seller
    delivery, created = Delivery.objects.get_or_create(
        order=order,
        defaults={
            "destination_latitude": order.destination_latitude,
            "destination_longitude": order.destination_longitude,
            "pickup_latitude": seller.latitude,
            "pickup_longitude": seller.longitude,
        },
    )
    if created:
        _dispatch(delivery)
    return delivery


def _dispatch(delivery):
    from logistics.tasks import notify_nearby_couriers_task

    transaction.on_commit(
        lambda: notify_nearby_couriers_task.delay(str(delivery.id)), robust=True
    )


def reopen_delivery(delivery):
    """Repropose à d'autres coursiers une course échouée (ligne verrouillée par l'appelant).
    Le code de confirmation change : le coursier précédent ne peut plus s'en servir."""
    delivery.previous_courier = delivery.courier
    delivery.courier = None
    delivery.status = "pending_assignment"
    delivery.confirmation_code = Delivery.new_confirmation_code()
    delivery.confirmation_attempts = 0
    delivery.confirmation_locked_until = None
    delivery.assigned_at = None
    delivery.picked_up_at = None
    delivery.courier_latitude = None
    delivery.courier_longitude = None
    delivery.courier_location_updated_at = None
    delivery.save()
    _dispatch(delivery)


def cancel_delivery(order):
    """Commande remboursée (verrouillée par l'appelant) : sa course n'a plus lieu d'être.
    Une course déjà terminée (livrée ou échouée) reste telle quelle."""
    Delivery.objects.filter(
        order=order,
        status__in=["pending_assignment", "assigned", "picked_up", "in_transit"],
    ).update(status="cancelled", updated_at=timezone.now())


def notify_nearby_couriers(delivery, radius_km=5, limit=5):
    """
    Diffuse la disponibilité d'une livraison aux coursiers en ligne les plus proches du point
    de pickup. Attribution "premier arrivé, premier servi" côté client via
    DeliveryViewSet.claim (atomique) — ce push est une optimisation de dispatch, pas une porte
    de sécurité : n'importe quel coursier en ligne peut réclamer via claim/, notifié ou non.
    L'attribution manuelle par le staff (assign/) reste disponible en parallèle à tout moment.
    """
    if delivery.pickup_latitude is None or delivery.pickup_longitude is None:
        logger.info(
            "Delivery %s sans coordonnées de pickup, pas de dispatch.", delivery.id
        )
        return

    from users.models import User

    candidates = User.objects.filter(
        is_active=True,
        is_courier=True,
        is_available=True,
        latitude__isnull=False,
        longitude__isnull=False,
    ).exclude(pk=delivery.previous_courier_id)
    nearby = []
    for courier in candidates:
        distance = haversine_km(
            delivery.pickup_latitude,
            delivery.pickup_longitude,
            courier.latitude,
            courier.longitude,
        )
        if distance <= radius_km:
            nearby.append((distance, courier))
    nearby.sort(key=lambda pair: pair[0])

    channel_layer = get_channel_layer()
    if channel_layer is None:
        return

    for _, courier in nearby[:limit]:
        async_to_sync(channel_layer.group_send)(
            f"courier_{courier.id}",
            {
                "type": "delivery.available",
                "delivery": {
                    "id": str(delivery.id),
                    "pickup_latitude": str(delivery.pickup_latitude),
                    "pickup_longitude": str(delivery.pickup_longitude),
                    "destination_latitude": (
                        str(delivery.destination_latitude)
                        if delivery.destination_latitude
                        else None
                    ),
                    "destination_longitude": (
                        str(delivery.destination_longitude)
                        if delivery.destination_longitude
                        else None
                    ),
                },
            },
        )
