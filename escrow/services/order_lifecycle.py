"""
Cycle de vie de la commande escrow : SEUL endroit qui écrit `Order.status` (SPEC-01).

    pending ──mark_paid──▶ paid_escrow ──mark_shipped──▶ shipped ──mark_delivered──▶ delivered
       │ expire, cancel         │ refund_unshipped          │ fail_delivery             │
       ▼                        ▼                           ▼                           │
    cancelled             refund_pending ◀──────────────────┘                           │
                                ▲  └──mark_refunded──▶ refunded                         │
                                │                                                       │
                                └────resolve_dispute──── disputed ◀────open_dispute─────┤
                                                            │                           │
                                      completed ◀───────────┴──── complete_and_release, │
                                                                  auto_release ◀────────┘

Chaque méthode est atomique, verrouille la commande (`select_for_update`), vérifie le statut
de départ et ne fait rien si la transition a déjà eu lieu. Ordre des verrous, partout :
commande, puis livraison, puis annonce.

L'argent ne bouge jamais ici. Une transition enregistre une intention (`Payout`) dans la même
transaction, exécutée ensuite par une tâche (SPEC-02). Une commande se dénoue une seule fois,
vendeur payé ou acheteur remboursé : `unique_settlement_per_order` le garantit en base.
"""

import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from PIL import Image

from escrow.models import Dispute
from escrow.models import DisputeImage
from escrow.models import Order
from escrow.services.delivery_hooks import on_order_paid
from escrow.services.payouts import paying_collect
from escrow.services.payouts import request_courier_payout
from escrow.services.payouts import request_late_payment_refund
from escrow.services.payouts import request_order_refund
from escrow.services.payouts import request_seller_payout
from logistics.models import Delivery
from logistics.services import cancel_delivery
from logistics.services import reopen_delivery
from marketplace import stock
from notifications.tasks import send_push_notification_task

logger = logging.getLogger(__name__)

Status = Order.Status

ALLOWED_TRANSITIONS = {
    Status.PENDING: {Status.PAID_ESCROW, Status.CANCELLED},
    Status.PAID_ESCROW: {Status.SHIPPED, Status.REFUND_PENDING},
    Status.SHIPPED: {Status.DELIVERED, Status.REFUND_PENDING},
    Status.DELIVERED: {Status.COMPLETED, Status.DISPUTED},
    Status.DISPUTED: {Status.COMPLETED, Status.REFUND_PENDING},
    Status.REFUND_PENDING: {Status.REFUNDED},
}

ACTIVE_DELIVERY_STATUSES = ("assigned", "picked_up", "in_transit")
_ALERT_REPEAT = timedelta(hours=24)


class OrderLifecycleError(Exception):
    """Transition de cycle de vie invalide (statut source inattendu)."""


def status_delay(status):
    """Temps laissé dans `status` avant l'action automatique, ou `None`."""
    return {
        Status.PENDING: timedelta(minutes=settings.ORDER_PAYMENT_MINUTES),
        Status.PAID_ESCROW: timedelta(hours=settings.ORDER_SHIPPING_HOURS),
        Status.SHIPPED: timedelta(hours=settings.ORDER_DELIVERY_ALERT_HOURS),
        Status.DELIVERED: timedelta(hours=settings.ORDER_RECEPTION_HOURS),
    }.get(status)


def _deadline(status):
    delay = status_delay(status)
    return timezone.now() + delay if delay else None


def _lock(order_id):
    return Order.objects.select_for_update().get(pk=order_id)


def _transition(order, target, actor=None, **fields):
    """Seule écriture de `Order.status`. La commande doit être verrouillée."""
    source = order.status
    if target not in ALLOWED_TRANSITIONS.get(source, ()):
        raise OrderLifecycleError(f"Passage de '{source}' à '{target}' impossible")
    order.status = target
    order.deadline_at = _deadline(target)
    for name, value in fields.items():
        setattr(order, name, value)
    order.save(update_fields=["status", "deadline_at", "updated_at", *fields])
    logger.info(
        "Order %s : %s -> %s (acteur %s)",
        order.id,
        source,
        target,
        getattr(actor, "id", None) or "système",
    )


def _set_deadline(order, deadline):
    order.deadline_at = deadline
    order.save(update_fields=["deadline_at", "updated_at"])


def _is_due(order, status):
    return (
        order.status == status
        and order.deadline_at is not None
        and order.deadline_at <= timezone.now()
    )


def _push(order, user_id, title, body):
    order_id = str(order.id)
    transaction.on_commit(
        lambda: send_push_notification_task.delay(
            user_id=user_id,
            title=title,
            body=body,
            data={"type": "order", "id": order_id},
        ),
        robust=True,
    )


def _payment_may_still_succeed(order):
    """Collecte dont l'issue n'est pas connue. Les webhooks se perdent : tant que la
    réconciliation n'a pas interrogé le fournisseur, l'acheteur a peut-être payé à temps.
    Attente bornée par `COLLECT_RECONCILIATION_MAX_ATTEMPTS` vérifications, ou par la durée
    d'une session si le fournisseur n'a jamais donné de référence (rien à vérifier)."""
    session_start = timezone.now() - timedelta(
        minutes=settings.COLLECT_RECONCILIATION_MINUTES
    )
    to_verify = Q(
        reconciliation_attempts__lt=settings.COLLECT_RECONCILIATION_MAX_ATTEMPTS
    ) & ~Q(provider_reference="")
    return (
        order.transactions.filter(transaction_type="collect", status="pending")
        .filter(to_verify | Q(created_at__gt=session_start))
        .exists()
    )


def _return_stock(order):
    if not order.holds_stock:
        return
    order.holds_stock = False
    order.save(update_fields=["holds_stock", "updated_at"])
    stock.return_units(order.listing_id, order.quantity)


def _cancel(order, actor=None):
    _transition(order, Status.CANCELLED, actor)
    _return_stock(order)


def _complete(order, actor=None):
    """Clôture et libération des fonds au vendeur : seul chemin vers `completed`."""
    _transition(order, Status.COMPLETED, actor, payout_at=timezone.now())
    # Sans effet si le reversement existe déjà (clé unique `release:{order_id}`).
    request_seller_payout(order)


def _refund(order, actor=None):
    """Remboursement de l'acheteur : seul chemin vers `refund_pending`."""
    if paying_collect(order) is None:
        raise OrderLifecycleError("Aucun paiement réussi à rembourser")
    if order.payouts.filter(settles_order=True).exists():
        raise OrderLifecycleError("Un reversement au vendeur existe déjà")
    never_shipped = order.status == Status.PAID_ESCROW
    _transition(order, Status.REFUND_PENDING, actor)
    request_order_refund(order)
    cancel_delivery(order)
    if never_shipped:
        _return_stock(order)
    _push(
        order,
        order.buyer_id,
        "Remboursement en cours",
        "Ta commande est annulée, tu vas être remboursé",
    )


def _refund_undelivered(order, actor=None):
    """Remboursement d'une commande expédiée mais jamais livrée : l'article est encore chez
    un coursier, son retour au vendeur est organisé par le staff."""
    _refund(order, actor)
    _push(
        order,
        order.listing.seller_id,
        "Livraison impossible",
        "La commande est annulée, nous te contactons pour le retour de l'article",
    )
    logger.error(
        "Order %s remboursée après expédition : organiser le retour de l'article au "
        "vendeur (dernier coursier : voir la livraison)",
        order.id,
    )


class OrderLifecycleService:
    @staticmethod
    @transaction.atomic
    def place(*, listing, quantity, **fields):
        """Crée la commande et retire ses unités du stock. `listing` doit être verrouillée
        (`stock.lock_listing`). Lève `stock.OutOfStock`."""
        stock.take_units(listing, quantity)
        return Order.objects.create(
            listing=listing,
            quantity=quantity,
            holds_stock=True,
            deadline_at=_deadline(Status.PENDING),
            **fields,
        )

    @staticmethod
    @transaction.atomic
    def mark_paid(txn):
        """
        Paiement encaissé (`txn`, collecte réussie) : `pending` → `paid_escrow`.

        Si la commande n'attend plus de paiement (expirée ou annulée pendant que l'acheteur
        validait), elle reste inchangée et le paiement est remboursé (R-14).
        """
        order = _lock(txn.order_id)
        if order.status != Status.PENDING:
            if order.paid_at is None or paying_collect(order) != txn:
                logger.warning(
                    "Collecte %s reçue pour order %s déjà '%s' : remboursement",
                    txn.id,
                    order.id,
                    order.status,
                )
                request_late_payment_refund(order, txn)
            return order
        _transition(order, Status.PAID_ESCROW, paid_at=timezone.now())
        stock.refresh_status(stock.lock_listing(order.listing_id))
        on_order_paid(order)
        return order

    @staticmethod
    @transaction.atomic
    def expire(order_id):
        """Commande non payée à l'échéance : `pending` → `cancelled`, unités remises en
        vente. Attend l'issue d'un paiement déjà lancé (`_payment_may_still_succeed`).
        """
        order = _lock(order_id)
        if not _is_due(order, Status.PENDING):
            return order
        if _payment_may_still_succeed(order):
            return order
        _cancel(order)
        _push(
            order,
            order.buyer_id,
            "Commande annulée",
            "Le délai de paiement est dépassé, tu peux commander à nouveau",
        )
        return order

    @staticmethod
    @transaction.atomic
    def cancel(order_id, actor):
        """Annulation par l'acheteur, tant qu'il n'a pas payé."""
        order = _lock(order_id)
        if order.status != Status.CANCELLED:
            _cancel(order, actor)
        return order

    @staticmethod
    @transaction.atomic
    def refund_unshipped(order_id):
        """Commande payée mais pas expédiée à l'échéance : remboursement."""
        order = _lock(order_id)
        if not _is_due(order, Status.PAID_ESCROW):
            return order
        _refund(order)
        _push(
            order,
            order.listing.seller_id,
            "Commande annulée",
            "Le délai d'expédition est dépassé, l'acheteur est remboursé",
        )
        return order

    @staticmethod
    @transaction.atomic
    def mark_shipped(order_id, actor):
        """Colis récupéré par le coursier : `paid_escrow` → `shipped`."""
        order = _lock(order_id)
        if order.status == Status.SHIPPED:
            # Repris par un second coursier après un échec : nouveau délai de livraison.
            _set_deadline(order, _deadline(Status.SHIPPED))
        else:
            _transition(order, Status.SHIPPED, actor)
        return order

    @staticmethod
    @transaction.atomic
    def mark_delivered(order_id, actor):
        """
        `shipped` → `delivered` : le coursier a saisi le code de confirmation. Enregistre son
        reversement, mais ne libère PAS les fonds au vendeur (`complete_and_release`).
        """
        order = _lock(order_id)
        if order.status == Status.DELIVERED:
            return order
        _transition(order, Status.DELIVERED, actor)
        delivery = Delivery.objects.filter(order=order).first()
        if delivery is not None:
            request_courier_payout(delivery)
        _push(
            order,
            order.buyer_id,
            "Commande livrée",
            "Ta commande est arrivée — confirme la réception",
        )
        return order

    @staticmethod
    @transaction.atomic
    def fail_delivery(delivery_id, actor, notes=None):
        """
        Livraison déclarée échouée (R-09). La course est reproposée à d'autres coursiers ; au
        `DELIVERY_MAX_FAILURES`-ième échec, l'acheteur est remboursé.
        """
        order = _lock(Delivery.objects.values_list("order_id").get(pk=delivery_id)[0])
        delivery = Delivery.objects.select_for_update().get(pk=delivery_id)
        if delivery.status == "failed":
            return delivery
        if delivery.status not in ACTIVE_DELIVERY_STATUSES or order.status not in (
            Status.PAID_ESCROW,
            Status.SHIPPED,
        ):
            raise OrderLifecycleError(
                f"Échec impossible : livraison '{delivery.status}', commande "
                f"'{order.status}'"
            )
        if notes is not None:
            delivery.notes = notes
        delivery.failed_attempts += 1
        logger.warning(
            "Livraison %s échouée (%s/%s), coursier %s, déclarée par %s",
            delivery.id,
            delivery.failed_attempts,
            settings.DELIVERY_MAX_FAILURES,
            delivery.courier_id,
            getattr(actor, "id", actor),
        )

        if delivery.failed_attempts < settings.DELIVERY_MAX_FAILURES:
            reopen_delivery(delivery)
            if order.status == Status.SHIPPED:
                # Plus de coursier : si personne ne reprend la course à temps, l'acheteur est
                # remboursé (`handle_overdue_delivery`).
                _set_deadline(order, _deadline(Status.PAID_ESCROW))
                logger.error(
                    "Livraison %s échouée après récupération : le colis est chez le "
                    "coursier %s, organiser sa remise au prochain",
                    delivery.id,
                    delivery.previous_courier_id,
                )
            _push(
                order,
                order.buyer_id,
                "Livraison reportée",
                "Nous cherchons un autre livreur pour ta commande",
            )
            return delivery

        delivery.status = "failed"
        delivery.save()
        if order.status == Status.SHIPPED:
            _refund_undelivered(order, actor)
        else:
            _refund(order, actor)
            _push(
                order,
                order.listing.seller_id,
                "Commande annulée",
                "La livraison a échoué, l'acheteur est remboursé",
            )
        return delivery

    @staticmethod
    @transaction.atomic
    def handle_overdue_delivery(order_id):
        """Commande expédiée sans livraison confirmée à l'échéance. Course sans repreneur :
        remboursement. Sinon le colis est chez un coursier : alerte au staff, qui peut
        déclarer l'échec dans l'admin."""
        order = _lock(order_id)
        if not _is_due(order, Status.SHIPPED):
            return order
        delivery = Delivery.objects.select_for_update().filter(order=order).first()
        if delivery is not None and delivery.status == "pending_assignment":
            _refund_undelivered(order)
            return order
        logger.error(
            "Order %s expédiée depuis plus de %s h sans livraison confirmée : contacter le "
            "coursier",
            order.id,
            settings.ORDER_DELIVERY_ALERT_HOURS,
        )
        _set_deadline(order, timezone.now() + _ALERT_REPEAT)
        return order

    @staticmethod
    @transaction.atomic
    def complete_and_release(order_id, actor):
        """
        L'acheteur confirme la réception : `delivered` → `completed` + reversement vendeur.

        Idempotent : deux appels concurrents sont sérialisés par le verrou, et le reversement
        porte une clé unique en base (`release:{order_id}`).
        """
        order = _lock(order_id)
        if order.status == Status.COMPLETED:
            return order
        if order.status != Status.DELIVERED:
            # Un litige ouvert ne se clôt que par la décision du staff.
            raise OrderLifecycleError(
                f"Clôture impossible depuis le statut '{order.status}'"
            )
        _complete(order, actor)
        _push(
            order,
            order.listing.seller_id,
            "Vente confirmée",
            "L'acheteur a confirmé la réception, ton paiement est en cours",
        )
        return order

    @staticmethod
    @transaction.atomic
    def auto_release(order_id):
        """Livrée, sans confirmation ni litige à l'échéance : fonds libérés au vendeur."""
        order = _lock(order_id)
        if not _is_due(order, Status.DELIVERED):
            return order
        _complete(order)
        _push(
            order,
            order.listing.seller_id,
            "Vente confirmée",
            "Le délai de réclamation est écoulé, ton paiement est en cours",
        )
        return order

    @staticmethod
    def open_dispute(order_id, actor, *, reason, description, images=()):
        """
        L'acheteur conteste une commande livrée, avant l'échéance : `delivered` → `disputed`,
        fonds bloqués jusqu'à la décision du staff. Renvoie le litige existant s'il y en a
        déjà un d'ouvert. `images` : fichiers déjà validés.
        """
        # Envoi des photos hors transaction : jamais de réseau sous le verrou.
        field = DisputeImage._meta.get_field("image")
        names = []
        try:
            for image in images:
                name = field.generate_filename(None, _image_name(image))
                names.append(field.storage.save(name, image))
            with transaction.atomic():
                order = _lock(order_id)
                if order.status != Status.DISPUTED:
                    if order.deadline_at and order.deadline_at <= timezone.now():
                        raise OrderLifecycleError("Le délai de réclamation est dépassé")
                    _transition(order, Status.DISPUTED, actor)
                    dispute = Dispute.objects.create(
                        order=order, reason=reason, description=description
                    )
                    DisputeImage.objects.bulk_create(
                        DisputeImage(dispute=dispute, image=name) for name in names
                    )
                    names = []
                    _push(
                        order,
                        order.listing.seller_id,
                        "Litige ouvert",
                        "L'acheteur conteste la commande, notre équipe va trancher",
                    )
                return order.dispute
        finally:
            # Photos non rattachées (transition refusée, ou litige déjà ouvert).
            for name in names:
                field.storage.delete(name)

    @staticmethod
    @transaction.atomic
    def resolve_dispute(order_id, actor, *, decision, note):
        """Décision du staff, tout ou rien : vendeur payé, ou acheteur remboursé."""
        order = _lock(order_id)
        dispute = Dispute.objects.select_for_update().filter(order=order).first()
        if dispute is None:
            raise OrderLifecycleError("Aucun litige sur cette commande")
        if dispute.decision:
            if dispute.decision == decision:
                return dispute
            raise OrderLifecycleError("Ce litige est déjà tranché")
        if actor.id in (order.buyer_id, order.listing.seller_id):
            raise OrderLifecycleError("Tu es partie à cette commande")

        if decision == Dispute.Decision.RELEASE:
            _complete(order, actor)
            _push(
                order,
                order.listing.seller_id,
                "Litige tranché en ta faveur",
                "Ton paiement est en cours",
            )
            _push(
                order,
                order.buyer_id,
                "Litige tranché",
                "La commande est clôturée en faveur du vendeur",
            )
        elif decision == Dispute.Decision.REFUND:
            _refund(order, actor)
            _push(
                order,
                order.listing.seller_id,
                "Litige tranché",
                "La commande est annulée, l'acheteur est remboursé",
            )
        else:
            raise OrderLifecycleError(f"Décision inconnue : '{decision}'")

        dispute.decision = decision
        dispute.resolution_note = note
        dispute.resolved_by = actor
        dispute.resolved_at = timezone.now()
        dispute.save()
        return dispute

    @staticmethod
    @transaction.atomic
    def mark_refunded(order_id):
        """Remboursement confirmé par le fournisseur : `refund_pending` → `refunded`."""
        order = _lock(order_id)
        if order.status != Status.REFUNDED:
            _transition(order, Status.REFUNDED)
        return order


def _image_name(image):
    # Jamais le nom envoyé par le client.
    with Image.open(image) as opened:
        extension = opened.format.lower()
    image.seek(0)
    return f"{uuid.uuid4().hex}.{extension}"
