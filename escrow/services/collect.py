"""
Collecte (encaissement de l'acheteur) : ouverture d'une session de paiement et application
du résultat vérifié par le fournisseur.

- `CollectService.start` : ouvre ou reprend la session de paiement d'une commande (appelé par
  `escrow.views.OrderViewSet.initiate_payment`). Déplacé hors de la vue par SPEC-03 lot 2
  (R-65), sans changement de comportement : la vue ne fait plus que permission, validation,
  appel au service et sérialisation.
- `apply_verified_collect_result` : point d'entrée UNIQUE de la transition `pending` ->
  `successful`/`failed` (+ `OrderLifecycleService.mark_paid` sur succès) — appelé à la fois
  par `escrow.views._CollectWebhookView._process` (webhook fournisseur), par
  `escrow.tasks.reconcile_pending_collects` (réconciliation Celery d'une collecte `pending`
  restée bloquée) et par `_resolve_stale_pending` ci-dessous. Factorisé ici pour ne JAMAIS
  dupliquer cette logique (même principe que la règle #3 de .claude/rules/escrow-core.md,
  appliquée ici à la transition `paid_escrow` plutôt qu'à la clôture de commande).
"""

import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone

from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.services.order_lifecycle import OrderLifecycleService
from escrow.services.providers import FLOW_USSD
from escrow.services.providers import get_payment_client
from escrow.services.providers import PaymentProviderError
from escrow.services.providers import PaymentRejectedError
from escrow.services.providers import STATUS_FAILED
from escrow.services.providers import STATUS_SUCCESSFUL

logger = logging.getLogger(__name__)

EXPECTED_CURRENCY = "XAF"


class CollectError(Exception):
    """Session de paiement impossible à ouvrir ou à reprendre (la vue la traduit en HTTP)."""


class OrderNotPayable(CollectError):
    """La commande n'est pas (ou plus) en attente de paiement."""


class CollectVerificationPending(CollectError):
    """Une collecte périmée n'a pas pu être revérifiée : fournisseur injoignable (R-23)."""


class CollectAlreadyInProgress(CollectError):
    """Slot de collecte pris par une requête concurrente entre la lecture et l'INSERT."""


class CollectInitializationFailed(CollectError):
    """Aucun fournisseur actif, ou l'initialisation a échoué chez lui ; slot libéré."""


class CollectPhoneRejected(CollectError):
    """Le fournisseur refuse le numéro (invalide, ou d'un autre opérateur que celui choisi) ;
    slot libéré. L'acheteur doit corriger sa saisie : réessayer à l'identique est inutile.
    """


def current_pending_collect(order):
    """
    Collecte `pending` en cours pour `order`, ou `None`. Au plus une à la fois par commande
    (contrainte unique `unique_pending_collect_per_order`, escrow/models.py). Lecture peu
    coûteuse : filtrée sur `order` (FK indexée), donc bornée au nombre de transactions de
    CETTE commande, indépendamment du volume total de la table.
    """
    return (
        order.transactions.filter(transaction_type="collect", status="pending")
        .order_by("-created_at")
        .first()
    )


def _reserve_collect_slot(order, reference, channel, phone_number):
    """
    Réserve, de façon atomique, le slot "collecte `pending`" de la commande (contrainte
    unique `unique_pending_collect_per_order`, escrow/models.py) AVANT tout appel fournisseur.

    Sans ce point d'entrée, deux requêtes concurrentes passant toutes les deux le check de
    lecture de `CollectService.start` déclencheraient chacune un VRAI appel fournisseur (ex.
    deux push USSD envoyés au même acheteur pour la même commande) avant que la contrainte ne
    tranche seulement sur l'écriture — la session perdante, jamais persistée, resterait un
    paiement fantôme si l'acheteur la complète quand même (le webhook correspondant ne
    trouverait alors aucune transaction à créditer). Trouvé par `escrow-reviewer` en PR 8.

    Renvoie la ligne réservée (`status="pending"`, sans `provider`/`provider_reference` —
    l'appelant les complète une fois l'appel fournisseur résolu, succès ou échec), ou `None`
    si le slot est resté occupé (course concurrente résiduelle, très rare). Lève
    `OrderNotPayable` si la commande a été annulée ou a expiré entre-temps : le verrou
    empêche d'ouvrir un paiement pendant que `OrderLifecycleService.expire` l'annule.
    """
    try:
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            expired = locked.deadline_at and locked.deadline_at <= timezone.now()
            if locked.status != Order.Status.PENDING or expired:
                raise OrderNotPayable()
            return PaymentTransaction.objects.create(
                order=order,
                transaction_type="collect",
                external_ref=reference,
                amount=order.total_amount,
                channel=channel,
                phone_number=phone_number,
                status="pending",
            )
    except IntegrityError:
        logger.warning(
            "Collecte concurrente détectée pour order %s ; slot déjà réservé par une autre "
            "requête, aucun appel fournisseur déclenché pour celle-ci",
            order.id,
        )
        return None


def _resolve_stale_pending(pending):
    """
    `pending` a dépassé `COLLECT_RECONCILIATION_MINUTES` sans résolution locale (pas de
    webhook reçu). Revérifie TOUJOURS auprès du fournisseur avant de la clôturer plutôt que de
    présumer un échec : les webhooks ne sont pas fiables à 100 % (fiabilité NotchPay en prod
    documentée en PR 7, REFACTOR_PLAN.md) — déclarer `failed` un paiement en réalité réussi
    ferait ignorer silencieusement le webhook tardif correspondant (garde
    `txn.status != "pending"` de `_CollectWebhookView._process`), et l'argent capté par le
    fournisseur ne serait jamais crédité à l'escrow.

    Renvoie `pending` à jour, ou `None` si le fournisseur est injoignable. Statut résultant à
    interpréter par l'appelant :
    - `successful` : la commande vient d'être créditée (l'appelant doit le refléter) ;
    - `pending` : toujours en cours côté fournisseur malgré le délai local, réutilisable ;
    - `failed` : confirmé par le fournisseur (ou aucun appel n'a jamais abouti chez lui), le
      slot est libre pour une nouvelle tentative.
    - `None` : vérification impossible. La ligne reste `pending` (SPEC-03, R-23) : la clôturer
      sans confirmation ferait ignorer le webhook tardif d'un paiement en réalité réussi, et
      l'acheteur paierait deux fois. La réconciliation (`reconcile_pending_collects`)
      tranchera avec une vraie réponse fournisseur.
    """
    if not pending.provider_reference:
        # Aucune référence fournisseur : l'initialisation n'a jamais abouti chez lui, il n'y
        # a aucun paiement à attendre.
        pending.status = "failed"
        pending.save(update_fields=["status"])
        return pending

    try:
        # Dans le `try` : une ligne ancienne sans `provider` retombe sur le fournisseur
        # actif, qui peut être indisponible — même traitement qu'un fournisseur injoignable.
        client = get_payment_client(pending.provider or None)
        verified = client.verify_payment(pending.provider_reference)
    except PaymentProviderError:
        logger.warning(
            "Impossible de revérifier la collecte %s (order %s) ; laissée pending jusqu'à "
            "une réponse du fournisseur",
            pending.id,
            pending.order_id,
        )
        return None

    with transaction.atomic():
        locked = PaymentTransaction.objects.select_for_update().get(pk=pending.pk)
        if locked.status == "pending":
            apply_verified_collect_result(locked, verified)
    pending.refresh_from_db()
    return pending


def _release_slot(txn, error):
    """Libère un slot réservé dont l'appel fournisseur n'a jamais abouti."""
    txn.status = "failed"
    txn.raw_response = {"error": error}
    txn.save(update_fields=["status", "raw_response"])


class CollectService:
    @staticmethod
    def start(order, *, phone_number="", channel="", return_url=None, cancel_url=None):
        """
        Ouvre une session de paiement pour `order`, ou reprend celle déjà en cours.

        Renvoie la collecte `pending` à présenter au frontend (`payment_flow`,
        `checkout_url`). `phone_number`/`channel` vides ensemble = mode page hébergée,
        réservé aux fournisseurs qui la proposent (pas NotchPay : push uniquement, garanti
        par `InitiatePaymentSerializer`).

        Lève :
        - `OrderNotPayable` : commande pas en attente de paiement, délai dépassé, ou créditée à l'instant
          par la revérification d'une collecte périmée ;
        - `CollectVerificationPending` : collecte périmée invérifiable (R-23), laissée
          `pending` pour la réconciliation ;
        - `CollectAlreadyInProgress` : course concurrente perdue sur le slot ;
        - `CollectPhoneRejected` : numéro refusé par le fournisseur (invalide ou d'un autre
          opérateur) ; le slot réservé est libéré ;
        - `CollectInitializationFailed` : aucun fournisseur actif, ou initialisation
          refusée ; le slot réservé est libéré.
        """
        if order.status != "pending":
            raise OrderNotPayable()

        pending = current_pending_collect(order)
        if pending is not None:
            still_fresh = pending.created_at >= timezone.now() - timedelta(
                minutes=settings.COLLECT_RECONCILIATION_MINUTES
            )
            if still_fresh:
                # Session récente encore valide côté fournisseur : on la renvoie telle quelle
                # plutôt que d'en ouvrir une seconde — c'est la reprise à proprement parler.
                return pending
            # Trop ancienne localement : peut n'être qu'un webhook en retard/perdu plutôt
            # qu'un paiement réellement abandonné — `_resolve_stale_pending` revérifie
            # toujours auprès du fournisseur avant de trancher (voir sa docstring).
            resolved = _resolve_stale_pending(pending)
            if resolved is None:
                raise CollectVerificationPending()
            if resolved.status == "successful":
                raise OrderNotPayable()
            if resolved.status == "pending":
                return resolved
            # "failed" : confirmé par le fournisseur — le slot est libre, on continue.

        # Suffixe aléatoire (pas un timestamp à la seconde près) : deux appels pour la même
        # commande dans la même seconde (reprise, retry frontend) généraient auparavant la
        # même `reference`, en collision sur la contrainte unique
        # `PaymentTransaction.external_ref`.
        reference = (
            f"SENTAA-{order.id.hex[:12].upper()}-{uuid.uuid4().hex[:10].upper()}"
        )

        # Réservation du slot AVANT tout appel fournisseur (voir docstring de
        # `_reserve_collect_slot`) : la contrainte unique tranche ici, jamais après un appel
        # réseau déjà effectué.
        txn = _reserve_collect_slot(order, reference, channel, phone_number)
        if txn is None:
            raise CollectAlreadyInProgress()

        try:
            client = get_payment_client()
        except PaymentProviderError:
            # Fournisseur actif désactivé (configuration refusée au démarrage par
            # `escrow.E001`, défense en profondeur ici) : libérer le slot réservé.
            logger.exception(
                "Aucun fournisseur de paiement actif pour order %s", order.id
            )
            _release_slot(txn, "payment_provider_unavailable")
            raise CollectInitializationFailed() from None
        try:
            result = client.initialize_payment(
                amount=order.total_amount,
                phone=phone_number or None,
                currency="XAF",
                reference=reference,
                channel=channel or None,
                return_url=return_url,
                cancel_url=cancel_url,
                description=f"Paiement escrow commande {order.id}",
            )
        except PaymentRejectedError:
            # Saisie à corriger (numéro invalide, ou d'un autre opérateur) : pas une panne.
            logger.warning(
                "Numéro refusé par %s pour order %s (canal %s)",
                client.name,
                order.id,
                channel,
            )
            _release_slot(txn, "phone_rejected")
            raise CollectPhoneRejected() from None
        except PaymentProviderError as exc:
            logger.exception(
                "Échec d'initialisation du paiement %s pour order %s",
                client.name,
                order.id,
            )
            if exc.provider_reference:
                # Appel ambigu (le fournisseur a créé la transaction, mais on ignore si
                # l'invite est partie) : libérer le créneau ferait ignorer le webhook d'un
                # paiement que l'acheteur a pu valider, et la réconciliation ne le verrait
                # pas (elle exclut les lignes sans `provider_reference`). On garde donc la
                # ligne `pending` avec sa référence ; la réconciliation tranche, et une
                # invite jamais partie expire côté fournisseur (statut `expired`, échec).
                txn.provider = client.name
                txn.provider_reference = exc.provider_reference
                txn.payment_flow = FLOW_USSD
                txn.raw_response = {"error": "charge_call_ambiguous"}
                txn.save(
                    update_fields=[
                        "provider",
                        "provider_reference",
                        "payment_flow",
                        "raw_response",
                    ]
                )
                raise CollectVerificationPending() from None
            # Le slot réservé ne doit pas rester `pending` indéfiniment pour un appel qui n'a
            # jamais abouti côté fournisseur : le libérer immédiatement plutôt que d'attendre
            # la réconciliation (`reconcile_pending_collects` ne revérifie que les lignes
            # ayant une `provider_reference`, absente ici).
            _release_slot(txn, "initialize_payment_failed")
            raise CollectInitializationFailed() from None

        if not result.provider_reference:
            logger.warning(
                "Réponse %s sans provider_reference pour order %s ; le webhook ne pourra "
                "pas vérifier l'origine du paiement pour cette transaction",
                client.name,
                order.id,
            )
        txn.provider = client.name
        txn.provider_reference = result.provider_reference or ""
        txn.payment_flow = result.payment_flow
        txn.checkout_url = result.checkout_url or ""
        txn.raw_response = result.raw
        txn.save(
            update_fields=[
                "provider",
                "provider_reference",
                "payment_flow",
                "checkout_url",
                "raw_response",
            ]
        )
        return txn


def _amount_is_acceptable(txn, verified):
    """
    Compare le montant encaissé selon le fournisseur à `txn.amount` (SPEC-03, R-27 ;
    décision du développeur, 2026-12-04) :
    - égal : crédit ;
    - supérieur : crédit, erreur loggée pour rembourser l'excédent à la main ;
    - inférieur, devise différente, ou montant/devise absents : refus.

    Renvoie `(acceptable, ecart)` : `acceptable` vaut `True` si la commande peut être
    créditée (toujours le cas en mode `COLLECT_AMOUNT_CHECK=log`, où les écarts sont
    seulement loggés) ; `ecart` est `None` si le montant est exact, sinon un dict stocké dans
    `raw_response["amount_mismatch"]` pour retrouver les paiements à rembourser.
    """
    expected = txn.amount
    received = verified.amount
    currency = (verified.currency or "").upper()
    mismatch = {
        "expected": str(expected),
        "expected_currency": EXPECTED_CURRENCY,
        "received": None if received is None else str(received),
        "received_currency": verified.currency,
    }

    if received is not None and currency == EXPECTED_CURRENCY:
        if received == expected:
            return True, None
        if received > expected:
            logger.error(
                "Collecte %s (order %s) : %s %s encaissés pour %s attendus ; commande "
                "créditée, excédent de %s à rembourser manuellement",
                txn.id,
                txn.order_id,
                received,
                currency,
                expected,
                received - expected,
            )
            return True, {
                **mismatch,
                "kind": "excess",
                "to_refund": str(received - expected),
            }

    enforce = getattr(settings, "COLLECT_AMOUNT_CHECK", "enforce") != "log"
    if received is None:
        kind = "missing"  # montant absent ou illisible dans la réponse fournisseur
    elif currency != EXPECTED_CURRENCY:
        kind = "currency"
    else:
        kind = "short"
    mismatch = {**mismatch, "kind": kind, "credited": not enforce}
    logger.error(
        "Collecte %s (order %s) : montant encaissé %s %s ne couvre pas les %s %s attendus "
        "(%s) ; remboursement manuel à prévoir",
        txn.id,
        txn.order_id,
        received,
        verified.currency,
        expected,
        EXPECTED_CURRENCY,
        (
            "commande NON créditée"
            if enforce
            else "mode log : commande créditée quand même"
        ),
    )
    return not enforce, mismatch


def apply_verified_collect_result(txn, verified):
    """
    Écrit `verified` sur `txn`. L'appelant est responsable d'avoir déjà verrouillé `txn`
    (`select_for_update`) dans un `transaction.atomic()` et vérifié `txn.status == "pending"`
    AVANT d'appeler cette fonction (idempotence : la garde d'entrée reste chez l'appelant, dont
    les payloads/critères diffèrent — payload webhook vs boucle de réconciliation).

    `txn.transaction_type == "collect"` gate l'appel à `OrderLifecycleService.mark_paid`
    (commande créditée, ou paiement remboursé si elle n'en attendait plus) : comportement historique de `_CollectWebhookView._process` (préservé tel
    quel), où `txn` est retrouvée par `external_ref` sans filtrer sur le type — un webhook
    fournisseur portant sur un `withdraw`/`courier_payout` peut donc, en théorie, atteindre
    cette fonction ; seule une collecte fait progresser la commande.

    Un succès dont le montant ne couvre pas `txn.amount` (voir `_amount_is_acceptable`)
    clôture la collecte en `failed` sans créditer la commande : l'acheteur peut relancer un
    paiement, et l'argent reçu est à rembourser manuellement. Tout écart (manque ou
    excédent) est consigné dans `raw_response["amount_mismatch"]`, pour retrouver ces
    paiements par une requête plutôt qu'en relisant les logs :
    `PaymentTransaction.objects.filter(raw_response__has_key="amount_mismatch")`.
    """
    txn.raw_response = verified.raw

    if verified.status == STATUS_SUCCESSFUL and txn.transaction_type == "collect":
        acceptable, mismatch = _amount_is_acceptable(txn, verified)
        if mismatch is not None:
            raw = (
                verified.raw
                if isinstance(verified.raw, dict)
                else {"raw": verified.raw}
            )
            txn.raw_response = {**raw, "amount_mismatch": mismatch}
        if not acceptable:
            txn.status = "failed"
            txn.save(update_fields=["status", "raw_response"])
            return

    if verified.status == STATUS_SUCCESSFUL:
        txn.status = "successful"
        txn.is_success = True
        txn.save(update_fields=["status", "is_success", "raw_response"])

        if txn.transaction_type == "collect":
            OrderLifecycleService.mark_paid(txn)
    elif verified.status == STATUS_FAILED:
        txn.status = "failed"
        txn.save(update_fields=["status", "raw_response"])
    else:
        txn.save(update_fields=["raw_response"])
