"""
Application d'un résultat fournisseur vérifié (`ProviderResult`) à une transaction `collect`.

Point d'entrée UNIQUE de la transition `pending` -> `successful`/`failed` (+ `Order.status` ->
`paid_escrow` sur succès) — appelé à la fois par `escrow.views._CollectWebhookView._process`
(webhook fournisseur) et par `escrow.tasks.reconcile_pending_collects` (réconciliation Celery
d'une collecte `pending` restée bloquée, ex. utilisateur qui a perdu le fil du paiement et dont
le webhook n'est jamais arrivé). Factorisé ici pour ne JAMAIS dupliquer cette logique entre les
deux chemins (même principe que la règle #3 de .claude/rules/escrow-core.md, appliquée ici à la
transition `paid_escrow` plutôt qu'à la clôture de commande).
"""

import logging

from django.conf import settings
from django.utils import timezone

from escrow.services.delivery_hooks import on_order_paid
from escrow.services.providers import STATUS_FAILED
from escrow.services.providers import STATUS_SUCCESSFUL

logger = logging.getLogger(__name__)

EXPECTED_CURRENCY = "XAF"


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

    `txn.transaction_type == "collect"` gate la transition `Order.status -> paid_escrow` +
    `on_order_paid` : comportement historique de `_CollectWebhookView._process` (préservé tel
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
            order = txn.order
            order.status = "paid_escrow"
            order.paid_at = timezone.now()
            order.save(update_fields=["status", "paid_at"])
            on_order_paid(order)
    elif verified.status == STATUS_FAILED:
        txn.status = "failed"
        txn.save(update_fields=["status", "raw_response"])
    else:
        txn.save(update_fields=["raw_response"])
