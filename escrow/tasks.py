"""
Tâches planifiées de l'escrow : exécution et suivi des reversements (SPEC-02), réconciliation
des collectes, échéances des commandes (SPEC-01). La logique vit dans
`escrow/services/payouts.py` et `escrow/services/order_lifecycle.py`.
"""

import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.db.models import Q
from django.utils import timezone

from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.models import Payout
from escrow.services import payouts
from escrow.services.collect import apply_verified_collect_result
from escrow.services.order_lifecycle import OrderLifecycleService
from escrow.services.providers import get_payment_client
from escrow.services.providers import PaymentProviderError

logger = logging.getLogger(__name__)

# Commandes traitées par passage et par tâche ; le reste attend le passage suivant.
DEADLINE_BATCH = 200


@shared_task
def execute_payout(payout_id):
    """Envoie un reversement au fournisseur. Livraison multiple sans risque (`acks_late`) :
    sans effet si le reversement n'est plus `requested`."""
    payouts.execute_payout(payout_id)


@shared_task
def reconcile_pending_payouts():
    """
    Filet des reversements : vérifie les envois en attente de confirmation, (re)lance ceux qui
    sont dus (tâche perdue, relance programmée, opérateur ou compte de nouveau disponible) et
    alerte sur les blocages. Renvoie (résolus, envoyés).
    """
    # Les deux listes sont figées avant tout appel : un reversement n'avance que d'un pas par
    # passage.
    now = timezone.now()
    to_verify = _ids(
        Payout.objects.filter(
            status=Payout.STATUS_SUBMITTED, next_attempt_at__lte=now
        ).exclude(provider_reference="")
    )
    to_execute = _ids(
        Payout.objects.filter(
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
            status=Payout.STATUS_REQUESTED,
        )
    )
    resolved = sum(_guarded(payouts.refresh_payout, pk) for pk in to_verify)
    executed = sum(_guarded(payouts.execute_payout, pk) for pk in to_execute)
    payouts.alert_stuck_payouts()
    return resolved, executed


def _ids(queryset):
    return list(queryset.order_by("created_at").values_list("pk", flat=True))


def _guarded(function, payout_id):
    """Une erreur inattendue sur un reversement ne doit pas bloquer les suivants."""
    try:
        return bool(function(payout_id))
    except Exception:
        logger.exception("Reversement %s : erreur inattendue", payout_id)
        return False


def _bump_attempts(pk):
    """Incrémente atomiquement `reconciliation_attempts` et renvoie la nouvelle valeur."""
    PaymentTransaction.objects.filter(pk=pk).update(
        reconciliation_attempts=F("reconciliation_attempts") + 1
    )
    return PaymentTransaction.objects.values_list(
        "reconciliation_attempts", flat=True
    ).get(pk=pk)


@shared_task
def reconcile_pending_collects():
    """
    Fait progresser les collectes (paiement acheteur) restées `pending` trop longtemps —
    utilisateur qui a perdu le fil d'un paiement déjà commencé sans jamais le terminer côté
    fournisseur, ou webhook jamais reçu. Sans cette tâche, la contrainte unique
    `unique_pending_collect_per_order` (escrow/models.py) bloquerait indéfiniment toute
    nouvelle tentative de paiement pour la commande concernée si aucun webhook n'arrive jamais
    — c'est le pendant, côté collecte, de `reconcile_pending_payouts` ci-dessus.

    `initiate_payment` (escrow/views.py) couvre déjà le cas où l'acheteur revient lui-même
    reprendre son paiement dans la fenêtre `COLLECT_RECONCILIATION_MINUTES` ; cette tâche
    couvre le cas où personne ne revient (le slot doit quand même se libérer). Renvoie le
    nombre de collectes résolues (`successful` ou `failed`).
    """
    minutes = settings.COLLECT_RECONCILIATION_MINUTES
    max_attempts = settings.COLLECT_RECONCILIATION_MAX_ATTEMPTS
    threshold = timezone.now() - timedelta(minutes=minutes)

    stuck = PaymentTransaction.objects.filter(
        transaction_type="collect",
        status="pending",
        created_at__lt=threshold,
        reconciliation_attempts__lt=max_attempts,
    ).exclude(provider_reference="")

    resolved = 0
    for txn in stuck:
        try:
            resolved += _reconcile_collect(txn, max_attempts)
        except Exception:
            # Une collecte en erreur ne bloque pas les suivantes, et compte comme une
            # vérification : l'expiration de sa commande attend ce compteur
            # (`order_lifecycle._payment_may_still_succeed`).
            attempts = _bump_attempts(txn.pk)
            logger.exception(
                "Réconciliation collecte : erreur inattendue pour %s (order %s, ref %s, "
                "tentative %s/%s) — vérifier le paiement chez le fournisseur",
                txn.id,
                txn.order_id,
                txn.provider_reference,
                attempts,
                max_attempts,
            )
    return resolved


def _reconcile_collect(txn, max_attempts):
    """Vérifie une collecte chez son fournisseur. Renvoie `True` si son issue est connue."""
    # Même fournisseur que celui ayant réellement traité la collecte (voir
    # payouts.refresh_payout pour la justification : PAYMENT_PROVIDER a pu changer
    # depuis la création de cette ligne).
    client = get_payment_client(txn.provider or None)
    try:
        result = client.verify_payment(txn.provider_reference)
    except PaymentProviderError:
        attempts = _bump_attempts(txn.pk)
        logger.warning(
            "Réconciliation collecte : verify_payment (%s) a échoué pour %s (ref %s, "
            "tentative %s/%s)",
            client.name,
            txn.id,
            txn.provider_reference,
            attempts,
            max_attempts,
        )
        if attempts >= max_attempts:
            logger.error(
                "Réconciliation collecte : paiement %s injoignable après %s tentatives "
                "(ref %s, order %s) — intervention manuelle requise",
                txn.id,
                attempts,
                txn.provider_reference,
                txn.order_id,
            )
        return False

    with transaction.atomic():
        locked = PaymentTransaction.objects.select_for_update().get(pk=txn.pk)
        if locked.status != "pending":
            # Résolue entre-temps (webhook, ou reprise par l'acheteur) : idempotent.
            return False
        locked.reconciliation_attempts += 1
        locked.save(update_fields=["reconciliation_attempts"])
        # Point d'entrée unique de la transition pending -> successful/failed (+
        # paid_escrow), partagé avec le webhook — voir escrow/services/collect.py.
        apply_verified_collect_result(locked, result)
        final_status = locked.status
        attempts_after = locked.reconciliation_attempts
        amount_refused = final_status == "failed" and "amount_mismatch" in (
            locked.raw_response or {}
        )

    if final_status in ("successful", "failed"):
        if amount_refused:
            # Déjà loggé en détail par apply_verified_collect_result (SPEC-03, R-27) :
            # paiement reçu mais insuffisant, à rembourser — pas un échec fournisseur.
            pass
        elif final_status == "failed":
            logger.error(
                "Réconciliation collecte : paiement %s marqué FAILED par le fournisseur "
                "(order %s, ref %s) — l'acheteur doit retenter",
                txn.id,
                txn.order_id,
                txn.provider_reference,
            )
    elif attempts_after >= max_attempts:
        logger.error(
            "Réconciliation collecte : paiement %s toujours 'pending' après %s "
            "tentatives (order %s, ref %s) — intervention manuelle requise",
            txn.id,
            attempts_after,
            txn.order_id,
            txn.provider_reference,
        )
    return final_status in ("successful", "failed")


def _process_due_orders(status, handler):
    """
    Applique `handler` (méthode du service) aux commandes de ce statut dont l'échéance est
    passée. Le service revérifie statut et échéance sous verrou : une tâche exécutée deux
    fois, ou en même temps qu'une action de l'utilisateur, est sans effet.
    """
    due = Order.objects.filter(status=status, deadline_at__lte=timezone.now())
    processed = 0
    for pk in list(
        due.order_by("deadline_at").values_list("pk", flat=True)[:DEADLINE_BATCH]
    ):
        try:
            order = handler(pk)
        except Exception:
            # Une commande en erreur ne bloque pas les suivantes. L'ERROR alerte Sentry, qui
            # regroupe les répétitions.
            logger.exception("Order %s : échéance '%s' non traitée", pk, status)
            continue
        processed += order.status != status
    return processed


@shared_task
def expire_unpaid_orders():
    """Annule les commandes non payées à temps et remet leurs unités en vente."""
    return _process_due_orders(Order.Status.PENDING, OrderLifecycleService.expire)


@shared_task
def refund_unshipped_orders():
    """Rembourse les commandes payées que le vendeur n'a pas expédiées à temps."""
    return _process_due_orders(
        Order.Status.PAID_ESCROW, OrderLifecycleService.refund_unshipped
    )


@shared_task
def check_overdue_deliveries():
    """Commandes expédiées et toujours pas livrées : remboursement si plus aucun coursier
    n'a la course, alerte au staff sinon."""
    return _process_due_orders(
        Order.Status.SHIPPED, OrderLifecycleService.handle_overdue_delivery
    )


@shared_task
def auto_release_delivered_orders():
    """Paie le vendeur quand l'acheteur n'a ni confirmé ni contesté à temps."""
    return _process_due_orders(
        Order.Status.DELIVERED, OrderLifecycleService.auto_release
    )
