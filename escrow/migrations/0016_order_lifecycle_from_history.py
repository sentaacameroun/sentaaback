"""
Met l'historique en conformité avec SPEC-01, sans déclencher aucun mouvement d'argent.

Les échéances partent de la date de la migration, pas de celle des commandes : aucune n'est
déjà dépassée au premier passage des nouvelles tâches.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import migrations
from django.db.models import Count
from django.utils import timezone

logger = logging.getLogger(__name__)

# Commandes qui retiennent ou ont consommé une unité, de la plus à la moins avancée.
OCCUPYING = ("completed", "disputed", "delivered", "shipped", "paid_escrow", "pending")


def forwards(apps, schema_editor):
    Order = apps.get_model("escrow", "Order")
    Payout = apps.get_model("escrow", "Payout")
    Dispute = apps.get_model("escrow", "Dispute")
    Listing = apps.get_model("marketplace", "Listing")
    Offer = apps.get_model("marketplace", "Offer")
    now = timezone.now()

    # `received`, jamais écrit par le code, disparaît. Fonds jamais libérés : `delivered`.
    received = Order.objects.filter(status="received").update(status="delivered")
    if received:
        logger.warning("Reprise : %s commande(s) 'received' -> 'delivered'", received)

    for status, delay in {
        "pending": timedelta(minutes=settings.ORDER_PAYMENT_MINUTES),
        "paid_escrow": timedelta(hours=settings.ORDER_SHIPPING_HOURS),
        "shipped": timedelta(hours=settings.ORDER_DELIVERY_ALERT_HOURS),
        "delivered": timedelta(hours=settings.ORDER_RECEPTION_HOURS),
    }.items():
        Order.objects.filter(status=status).update(deadline_at=now + delay)

    # Sans ligne `Dispute`, une commande en litige ne pourrait pas être tranchée.
    for order in Order.objects.filter(status="disputed", dispute__isnull=True):
        Dispute.objects.create(
            order=order, reason="other", description="Litige antérieur à SPEC-01."
        )

    # Un seul reversement vendeur par commande depuis SPEC-02 (clé `release:{order}`).
    Payout.objects.filter(kind="seller").update(settles_order=True)

    # Une annonce valait un exemplaire, sans jamais être retirée de la vente. Une seule
    # commande par annonce retient cette unité : plusieurs annulations ne doivent pas en
    # remettre plusieurs en stock.
    for listing in Listing.objects.filter(orders__status__in=OCCUPYING).distinct():
        orders = list(
            Order.objects.filter(listing=listing, status__in=OCCUPYING).order_by(
                "created_at"
            )
        )
        holder = min(orders, key=lambda order: OCCUPYING.index(order.status))
        Order.objects.filter(pk=holder.pk).update(holds_stock=True)
        # Les autres commandes non payées ne correspondent à aucun exemplaire. Un paiement
        # encore en cours sur l'une d'elles sera remboursé automatiquement.
        Order.objects.filter(listing=listing, status="pending").exclude(
            pk=holder.pk
        ).update(status="cancelled", deadline_at=None)
        if len(orders) > 1:
            logger.warning(
                "Reprise : annonce %s commandée %s fois pour un exemplaire",
                listing.pk,
                len(orders),
            )
        listing.quantity = 0
        if listing.status == "active":
            listing.status = "reserved" if holder.status == "pending" else "sold"
        listing.save(update_fields=["quantity", "status"])
    Listing.objects.filter(status="sold").update(quantity=0)

    Offer.objects.filter(status="accepted").update(
        accepted_at=now, expires_at=now + timedelta(hours=settings.OFFER_VALIDITY_HOURS)
    )
    # Une offre ne sert plus qu'à une commande : la première garde le lien. Les montants des
    # autres, déjà figés, ne changent pas.
    reused = (
        Order.objects.filter(offer__isnull=False)
        .order_by()
        .values("offer")
        .annotate(total=Count("pk"))
        .filter(total__gt=1)
    )
    for row in list(reused):
        orders = Order.objects.filter(offer=row["offer"]).order_by("created_at")
        extra = list(orders.values_list("pk", flat=True)[1:])
        Order.objects.filter(pk__in=extra).update(offer=None)
        logger.warning("Reprise : offre %s détachée de %s", row["offer"], extra)


class Migration(migrations.Migration):

    dependencies = [
        ("escrow", "0015_order_lifecycle"),
        ("marketplace", "0005_stock_and_offer_expiry"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
