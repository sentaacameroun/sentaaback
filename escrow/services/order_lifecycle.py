"""
Service de cycle de vie de la commande escrow — point d'entrée UNIQUE des transitions
terminales (BLOQUANT #1 de l'audit : double reversement possible).

Avant ce service, deux chemins indépendants clôturaient la commande et libéraient les fonds
(`escrow.confirm_reception` et `logistics.confirm_delivery`), chacun avec sa propre garde,
sans idempotence → le vendeur pouvait être payé deux fois. Toute la logique de clôture vit
désormais ici, derrière un flux en deux étapes séquentielles décidé avec le développeur
(question ouverte #2 de l'audit) :

    shipped ──mark_delivered (coursier a saisi le code)──▶ delivered
    delivered ──complete_and_release (acheteur confirme)──▶ completed + fonds au vendeur

Un SEUL chemin libère les fonds au vendeur (`complete_and_release`), à la confirmation de
l'acheteur. Chaque méthode est atomique (`transaction.atomic` + `select_for_update`).

Les reversements (vendeur ici, livreur dans `mark_delivered`) sont enregistrés comme des
intentions (`Payout`) dans la MÊME transaction que le changement de statut, puis exécutés
par une tâche (SPEC-02) : un crash juste après le commit ne peut plus faire disparaître un
paiement. L'idempotence repose sur `Payout.idempotency_key`, unique en base
(voir .claude/rules/escrow-core.md, règle #2).
"""

import logging

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils import timezone

from escrow.models import Order
from escrow.models import Payout
from escrow.services.payouts import request_courier_payout
from escrow.services.payouts import request_seller_payout
from escrow.services.payouts import seller_payout_key
from notifications.tasks import send_push_notification_task

logger = logging.getLogger(__name__)


class OrderLifecycleError(Exception):
    """Transition de cycle de vie invalide (statut source inattendu)."""


class OrderLifecycleService:
    @staticmethod
    def mark_delivered(order_id, actor):
        """
        `shipped` → `delivered`. Marque la commande comme physiquement livrée (le coursier
        a saisi le code de confirmation). Ne libère PAS les fonds au vendeur : seule la
        confirmation acheteur (`complete_and_release`) le fait. Enregistre en revanche le
        reversement du livreur, dans la même transaction.

        Idempotent : un second appel sur une commande déjà `delivered` est un no-op.
        Lève `OrderLifecycleError` si la commande n'est ni `shipped` ni `delivered`.
        """
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_id)

            if order.status == "delivered":
                return order
            if order.status != "shipped":
                raise OrderLifecycleError(
                    f"Passage à 'delivered' impossible depuis le statut '{order.status}'"
                )

            order.status = "delivered"
            order.save(update_fields=["status", "updated_at"])

            try:
                delivery = order.delivery
            except ObjectDoesNotExist:
                delivery = None
            if delivery is not None:
                request_courier_payout(delivery)

            transaction.on_commit(
                lambda: send_push_notification_task.delay(
                    user_id=order.buyer_id,
                    title="Commande livrée",
                    body="Ta commande est arrivée — confirme la réception",
                    data={"type": "order", "id": str(order.id)},
                ),
                robust=True,
            )

        logger.info(
            "Order %s marquée 'delivered' par l'acteur %s",
            order.id,
            getattr(actor, "id", actor),
        )
        return order

    @staticmethod
    def complete_and_release(order_id, actor):
        """
        `delivered` → `completed` + reversement au vendeur.

        Idempotent : le reversement porte la clé `release:{order_id}` (unique en base). Deux
        appels concurrents sont sérialisés par `select_for_update` (le second lit `completed`
        et fait un no-op). Lève `OrderLifecycleError` si la commande n'est ni `delivered` ni
        déjà `completed`.
        """
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_id)

            if (
                order.status == "completed"
                or Payout.objects.filter(
                    idempotency_key=seller_payout_key(order_id)
                ).exists()
            ):
                # Déjà clôturée / fonds déjà libérés : no-op sûr.
                return order

            if order.status != "delivered":
                raise OrderLifecycleError(
                    f"Clôture impossible depuis le statut '{order.status}' "
                    "(la commande doit d'abord être 'delivered')"
                )

            order.status = "completed"
            order.payout_at = timezone.now()
            order.save(update_fields=["status", "payout_at", "updated_at"])
            request_seller_payout(order)

            transaction.on_commit(
                lambda: send_push_notification_task.delay(
                    user_id=order.listing.seller_id,
                    title="Vente confirmée",
                    body="L'acheteur a confirmé la réception, ton paiement est en cours",
                    data={"type": "order", "id": str(order.id)},
                ),
                robust=True,
            )

        logger.info(
            "Order %s clôturée et reversement vendeur enregistré par l'acteur %s",
            order.id,
            getattr(actor, "id", actor),
        )
        return order
