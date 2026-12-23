"""
Reversements vendeur et livreur (SPEC-02), et remboursements de l'acheteur (SPEC-01).

Un reversement est d'abord une INTENTION (`Payout`), enregistrée dans la transaction qui
prend la décision métier (`request_seller_payout`, `request_courier_payout`,
`request_order_refund`, `request_late_payment_refund`). Elle est ensuite exécutée par la tâche `escrow.tasks.execute_payout`, seul chemin vers `initialize_transfer`.

Protection contre le double virement :

- une seule intention par commande ou livraison (`Payout.idempotency_key`, unique) ;
- `submitted` et la ligne de tentative sont commités AVANT l'appel réseau ;
- une seule tentative vivante par reversement (`unique_live_transaction_per_payout`) ;
- une nouvelle tentative n'a lieu que si la précédente a échoué de façon CERTAINE. Une issue
  inconnue (timeout, 5xx, crash) reste `submitted` jusqu'à vérification humaine ;
- `Payout.uncertain` : dès qu'un doute existe sur un envoi passé, plus aucune relance sans
  attestation humaine ;
- chaque tentative porte sa propre référence : NotchPay refuse une référence déjà utilisée,
  même après un échec.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from phonenumber_field.phonenumber import to_python

from escrow.models import PaymentTransaction
from escrow.models import Payout
from escrow.services.providers import ChannelUnavailableError
from escrow.services.providers import get_payment_client
from escrow.services.providers import InvalidAmountError
from escrow.services.providers import PaymentProviderError
from escrow.services.providers import PaymentRejectedError
from escrow.services.providers import ProviderResult
from escrow.services.providers import STATUS_FAILED
from escrow.services.providers import STATUS_SUCCESSFUL
from notifications.tasks import send_push_notification_task
from users.models import PayoutAccount

logger = logging.getLogger(__name__)

CURRENCY = "XAF"

_TRANSACTION_TYPES = {
    "seller": "withdraw",
    "courier": "courier_payout",
    "refund": "refund",
}
_DESCRIPTIONS = {
    "seller": "Reversement vendeur",
    "courier": "Reversement livreur",
    "refund": "Remboursement acheteur",
}
_PAID_MESSAGES = {
    "seller": ("Paiement reçu", "Tu as été payé pour ton annonce"),
    "courier": ("Paiement reçu", "Tu as été payé pour ta livraison"),
    "refund": ("Remboursement reçu", "Ta commande a été remboursée"),
}

# Délais (minutes) selon le nombre d'essais déjà faits ; le dernier se répète.
_RETRY_DELAYS = (15, 60, 180, 720)
_VERIFY_DELAYS = (5, 10, 15, 30, 60, 180, 360, 720)
_FIRST_VERIFY_DELAY = 2
_CHANNEL_RECHECK_MINUTES = 15
# Opérateur fermé découvert à l'envoi (information absente de /channels) : chaque essai
# coûte un appel refusé, on les espace.
_CHANNEL_REFUSED_DELAYS = (60, 180, 360, 720)
# L'activation d'un compte débloque tout de suite ; ce délai ne sert qu'à rappeler le
# bénéficiaire.
_ACCOUNT_REMINDER_MINUTES = 3 * 24 * 60
# Au-delà, un appel sans réponse enregistrée n'est plus « en cours » : l'issue est inconnue.
IN_FLIGHT_MINUTES = 5
_ALERT_REPEAT_HOURS = 24
_HELD_ALERT_DAYS = 7


class PayoutError(Exception):
    """Opération manuelle refusée sur un reversement (message destiné à l'admin)."""


def _delay(delays, count):
    return timedelta(minutes=delays[min(count, len(delays)) - 1])


def seller_payout_key(order_id):
    return f"release:{order_id}"


def courier_payout_key(delivery_id):
    return f"courier_payout:{delivery_id}"


def refund_key(order_id):
    return f"refund:{order_id}"


def late_refund_key(collect_id):
    return f"refund_late:{collect_id}"


def _enqueue(payout_id):
    """À la validation de la transaction seulement. `robust` : un broker indisponible ne fait
    pas échouer une clôture déjà commitée, la tâche planifiée reprendra l'intention."""
    from escrow.tasks import execute_payout as execute_payout_task

    transaction.on_commit(
        lambda: execute_payout_task.delay(str(payout_id)), robust=True
    )


def _notify(payout, title, body):
    user_id, order_id = payout.beneficiary_id, str(payout.order_id)
    transaction.on_commit(
        lambda: send_push_notification_task.delay(
            user_id=user_id,
            title=title,
            body=body,
            data={"type": "order", "id": order_id},
        ),
        robust=True,
    )


def default_payout_account(user_id):
    return PayoutAccount.objects.filter(user_id=user_id, is_default=True).first()


def paying_collect(order):
    """Collecte qui a payé la commande. Les paiements tardifs, rendus à part, sont exclus."""
    return (
        order.transactions.filter(transaction_type="collect", status="successful")
        .exclude(refund__settles_order=False)
        .order_by("created_at")
        .first()
    )


def _destination(payout):
    """(numéro, opérateur) à créditer, ou `None`. Un remboursement repart vers le numéro qui
    a payé ; il est inconnu si l'acheteur a payé par page hébergée (carte)."""
    if payout.kind == "refund":
        collect = payout.refunded_collect
        if not (collect and collect.phone_number and collect.channel):
            return None
        # Saisi librement au paiement ; les virements attendent un numéro international.
        number = to_python(collect.phone_number, region="CM")
        phone = number.as_e164 if number.is_valid() else collect.phone_number
        return phone, collect.channel
    account = payout.payout_account
    return (str(account.msisdn), account.operator) if account else None


# --- Intention ---------------------------------------------------------------------------


def _request_payout(*, key, order, kind, beneficiary_id, amount, **fields):
    if amount <= 0:
        logger.warning(
            "Aucun reversement %s pour order %s : montant nul", kind, order.id
        )
        return None
    payout, created = Payout.objects.get_or_create(
        idempotency_key=key,
        defaults={
            "order": order,
            "kind": kind,
            "beneficiary_id": beneficiary_id,
            "payout_account": (
                None if kind == "refund" else default_payout_account(beneficiary_id)
            ),
            "amount": amount,
            **fields,
        },
    )
    if created:
        _enqueue(payout.pk)
    return payout


def request_seller_payout(order):
    """Intention de verser `item_price - service_fee` au vendeur. À appeler dans la
    transaction qui clôture la commande. No-op si elle existe déjà."""
    return _request_payout(
        key=seller_payout_key(order.id),
        order=order,
        kind="seller",
        beneficiary_id=order.listing.seller_id,
        amount=order.item_price - order.service_fee,
        settles_order=True,
    )


def request_order_refund(order):
    """Intention de rembourser l'acheteur : tout ce qu'il a payé, sauf les frais de livraison
    si un coursier a livré (SPEC-01, décision 5). À appeler dans la transaction qui annule la
    commande. No-op si elle existe déjà."""
    amount = order.total_amount
    if order.payouts.filter(kind="courier").exists():
        amount -= order.shipping_fee
    return _request_payout(
        key=refund_key(order.id),
        order=order,
        kind="refund",
        beneficiary_id=order.buyer_id,
        amount=amount,
        refunded_collect=paying_collect(order),
        settles_order=True,
    )


def request_late_payment_refund(order, collect):
    """Intention de rendre en entier un paiement arrivé sur une commande qui n'en attendait
    plus. Sans effet sur la commande."""
    return _request_payout(
        key=late_refund_key(collect.id),
        order=order,
        kind="refund",
        beneficiary_id=order.buyer_id,
        amount=collect.amount,
        refunded_collect=collect,
    )


def request_courier_payout(delivery):
    """Intention de verser `shipping_fee` au livreur. À appeler dans la transaction qui
    confirme la livraison. No-op sans livreur, ou si elle existe déjà."""
    if delivery.courier_id is None:
        logger.warning("Livraison %s confirmée sans livreur à payer", delivery.id)
        return None
    return _request_payout(
        key=courier_payout_key(delivery.id),
        order=delivery.order,
        kind="courier",
        beneficiary_id=delivery.courier_id,
        amount=delivery.order.shipping_fee,
    )


# --- Exécution ---------------------------------------------------------------------------


def execute_payout(payout_id):
    """Envoie un reversement `requested`. Sans effet dans tout autre état : la tâche peut
    être livrée plusieurs fois ou en parallèle. Renvoie `True` si un appel a été tenté.
    """
    try:
        client = get_payment_client()
    except PaymentProviderError as exc:
        with transaction.atomic():
            payout = _lock_due_payout(payout_id)
            if payout is not None:
                payout.attempts += 1
                _retry_or_fail(payout, exc)
        return False

    # Appel réseau (mis en cache) : jamais sous le verrou.
    unavailable = client.unavailable_payout_channels()

    claimed = _claim(payout_id, client, unavailable)
    if claimed is None:
        return False
    payout, txn = claimed

    try:
        result = client.initialize_transfer(
            amount=payout.amount,
            account_number=txn.phone_number,
            channel=txn.channel,
            currency=CURRENCY,
            reference=txn.idempotency_key,
            description=f"{_DESCRIPTIONS[payout.kind]} commande {payout.order_id}",
            beneficiary_name=(
                f"{payout.beneficiary.first_name} {payout.beneficiary.last_name}"
            ).strip(),
        )
    except Exception as exc:
        if getattr(exc, "not_executed", False):
            _record_refusal(txn.pk, exc)
        else:
            # Timeout, 5xx, réponse illisible, erreur inattendue : le virement est peut-être
            # parti. Surtout ne pas renvoyer.
            _record_unknown_outcome(txn.pk, exc)
        return True

    _record_result(txn.pk, result)
    return True


def _lock_due_payout(payout_id):
    payout = Payout.objects.select_for_update().filter(pk=payout_id).first()
    if payout is None or payout.status != Payout.STATUS_REQUESTED:
        return None
    if payout.next_attempt_at and payout.next_attempt_at > timezone.now():
        return None
    return payout


def _claim(payout_id, client, unavailable_channels):
    """Passe le reversement en `submitted` et crée la ligne de tentative, avant l'appel
    réseau. Renvoie `None` s'il n'y a rien à envoyer (déjà pris, ou mis en attente)."""
    with transaction.atomic():
        payout = _lock_due_payout(payout_id)
        if payout is None:
            return None

        if _unlinked_live_transactions(payout).exists():
            # Virement de l'ancien système, sans lien avec un `Payout` : l'argent est
            # peut-être déjà parti.
            payout.uncertain = True
            _fail(
                payout, "un autre virement existe dans le journal pour cette commande"
            )
            return None

        if payout.kind != "refund" and payout.payout_account is None:
            payout.payout_account = default_payout_account(payout.beneficiary_id)
        destination = _destination(payout)
        if destination is None:
            if payout.kind == "refund":
                _fail(
                    payout,
                    "numéro de l'acheteur inconnu (page hébergée) : à rembourser depuis le "
                    "tableau de bord du fournisseur, puis à déclarer ici",
                )
            else:
                _hold(payout, Payout.HOLD_NO_ACCOUNT, _ACCOUNT_REMINDER_MINUTES)
            return None
        phone_number, operator = destination
        if operator in unavailable_channels:
            _hold(payout, Payout.HOLD_CHANNEL, _CHANNEL_RECHECK_MINUTES)
            return None

        number = payout.transactions.count() + 1
        reference = payout.idempotency_key
        if number > 1:
            reference = f"{reference}:attempt:{number}"
        now = timezone.now()
        txn = PaymentTransaction.objects.create(
            order_id=payout.order_id,
            payout=payout,
            transaction_type=_TRANSACTION_TYPES[payout.kind],
            idempotency_key=reference,
            provider=client.name,
            amount=payout.amount,
            channel=operator,
            phone_number=phone_number,
            status="pending",
        )
        payout.status = Payout.STATUS_SUBMITTED
        payout.attempts += 1
        payout.hold_reason = ""
        payout.last_error = ""
        payout.provider = client.name
        payout.provider_reference = ""
        payout.submitted_at = now
        payout.alerted_at = None
        payout.next_attempt_at = now + timedelta(minutes=_FIRST_VERIFY_DELAY)
        payout.save()
        return payout, txn


def _unlinked_live_transactions(payout):
    return PaymentTransaction.objects.filter(
        order_id=payout.order_id,
        transaction_type=_TRANSACTION_TYPES[payout.kind],
        payout__isnull=True,
        status__in=["pending", "successful"],
    )


def _hold(payout, reason, minutes, notify=None):
    """Fonds conservés, aucun essai consommé : reprise automatique plus tard."""
    if reason == Payout.HOLD_NO_ACCOUNT:
        # À chaque passage (tous les 3 jours) : c'est le rappel.
        _notify(
            payout,
            "Paiement en attente",
            "Ajoute ton compte de paiement pour recevoir ton argent",
        )
    elif notify if notify is not None else payout.hold_reason != reason:
        _notify(
            payout,
            (
                "Remboursement en attente"
                if payout.kind == "refund"
                else "Paiement en attente"
            ),
            "Ton opérateur est momentanément indisponible, le paiement partira dès son "
            "retour",
        )
    payout.hold_reason = reason
    payout.next_attempt_at = timezone.now() + timedelta(minutes=minutes)
    payout.save()


def _lock_live_attempt(txn_id):
    """Verrouille le reversement puis sa tentative (toujours dans cet ordre). `None` si la
    tentative a été tranchée entre-temps."""
    payout_id = PaymentTransaction.objects.values_list("payout_id", flat=True).get(
        pk=txn_id
    )
    payout = Payout.objects.select_for_update().get(pk=payout_id)
    txn = PaymentTransaction.objects.select_for_update().get(pk=txn_id)
    if payout.status != Payout.STATUS_SUBMITTED or txn.status != "pending":
        return None
    return payout, txn


def _record_result(txn_id, result):
    with transaction.atomic():
        locked = _lock_live_attempt(txn_id)
        if locked is None:
            _record_late_result(txn_id, result)
            return
        payout, txn = locked
        if not result.provider_reference:
            _mark_unknown(
                payout, txn, "réponse sans référence de transfert", result.raw
            )
            return
        txn.provider_reference = payout.provider_reference = result.provider_reference
        _apply_status(payout, txn, result)


def _record_late_result(txn_id, result):
    """Un humain a déclaré ce virement inexistant alors que la réponse arrivait : on garde sa
    référence et on bloque la relance si elle n'est pas encore partie."""
    txn = PaymentTransaction.objects.get(pk=txn_id)
    payout = Payout.objects.select_for_update().get(pk=txn.payout_id)
    txn.provider_reference = result.provider_reference or ""
    txn.save(update_fields=["provider_reference"])
    if payout.status != Payout.STATUS_SUCCEEDED:
        # Même si une nouvelle tentative est déjà partie : plus aucune relance automatique.
        payout.uncertain = True
        payout.save(update_fields=["uncertain", "updated_at"])
    if payout.status == Payout.STATUS_REQUESTED:
        _fail(
            payout, f"le virement déclaré inexistant existe : {txn.provider_reference}"
        )
    logger.error(
        "Reversement %s : réponse du fournisseur reçue après la clôture de la tentative "
        "(référence %s) — risque de double virement, à vérifier",
        payout.id,
        result.provider_reference,
    )


def _record_unknown_outcome(txn_id, exc):
    with transaction.atomic():
        locked = _lock_live_attempt(txn_id)
        if locked is not None:
            _mark_unknown(*locked, str(exc) or type(exc).__name__, None)


def _mark_unknown(payout, txn, detail, raw):
    txn.raw_response = {"error": "payout_outcome_unknown", "detail": detail[:500]}
    if raw:
        txn.raw_response["raw"] = raw
    txn.save(update_fields=["raw_response"])
    payout.last_error = detail[:500]
    payout.next_attempt_at = None
    payout.alerted_at = timezone.now()
    payout.save()
    logger.error(
        "Reversement %s (order %s, référence %s) : issue de l'appel inconnue — vérifier chez "
        "le fournisseur avant toute relance",
        payout.id,
        payout.order_id,
        txn.idempotency_key,
    )


def _record_refusal(txn_id, exc):
    with transaction.atomic():
        locked = _lock_live_attempt(txn_id)
        if locked is None:
            return
        payout, txn = locked
        channel_closed = isinstance(exc, ChannelUnavailableError)
        rejected = isinstance(exc, PaymentRejectedError)
        previous_refusals = payout.transactions.filter(
            raw_response__error="channel_unavailable"
        ).count()
        txn.status = "failed"
        txn.raw_response = {
            "error": (
                "channel_unavailable"
                if channel_closed
                else "payout_rejected" if rejected else "payout_call_failed"
            ),
            "detail": str(exc)[:500],
        }
        txn.save(update_fields=["status", "raw_response"])

        if channel_closed:
            # Opérateur fermé, découvert à l'envoi : une attente, pas un échec.
            payout.status = Payout.STATUS_REQUESTED
            payout.attempts -= 1
            payout.last_error = str(exc)[:500]
            delays = _CHANNEL_REFUSED_DELAYS
            _hold(
                payout,
                Payout.HOLD_CHANNEL,
                delays[min(previous_refusals, len(delays) - 1)],
                notify=previous_refusals == 0,
            )
        elif rejected or isinstance(exc, InvalidAmountError):
            # Données refusées : renvoyer la même demande donnerait le même refus.
            _fail(payout, str(exc))
            if getattr(exc, "recipient_refused", False) and payout.kind != "refund":
                _notify(
                    payout,
                    "Paiement refusé",
                    "Vérifie le numéro et l'opérateur de ton compte de paiement",
                )
        else:
            _retry_or_fail(payout, exc)


def _apply_status(payout, txn, result):
    """Applique un statut confirmé par le fournisseur. Lignes verrouillées par l'appelant."""
    now = timezone.now()
    txn.raw_response = result.raw
    if result.status == STATUS_SUCCESSFUL:
        txn.status = "successful"
        txn.is_success = True
        txn.save()
        payout.status = Payout.STATUS_SUCCEEDED
        payout.uncertain = False
        payout.completed_at = now
        payout.next_attempt_at = None
        payout.last_error = ""
        payout.save()
        if payout.kind == "refund" and payout.settles_order:
            from escrow.services.order_lifecycle import OrderLifecycleService

            OrderLifecycleService.mark_refunded(payout.order_id)
        _notify(payout, *_PAID_MESSAGES[payout.kind])
        logger.info("Reversement %s payé (order %s)", payout.id, payout.order_id)
    elif result.status == STATUS_FAILED:
        txn.status = "failed"
        txn.save()
        if result.needs_review:
            payout.uncertain = True
        _retry_or_fail(payout, "transfert échoué ou annulé chez le fournisseur")
    else:
        txn.save()
        payout.next_attempt_at = now + (
            _delay(_VERIFY_DELAYS, txn.reconciliation_attempts)
            if txn.reconciliation_attempts
            else timedelta(minutes=_FIRST_VERIFY_DELAY)
        )
        payout.save()


def _retry_or_fail(payout, error):
    """Échec CERTAIN : relance automatique bornée, puis `failed`. Aucune relance automatique
    s'il reste un doute sur un envoi passé (`uncertain`)."""
    if (
        payout.uncertain
        or payout.attempts >= settings.PAYOUT_RECONCILIATION_MAX_ATTEMPTS
    ):
        _fail(payout, str(error))
        return
    payout.status = Payout.STATUS_REQUESTED
    payout.last_error = str(error)[:500]
    payout.next_attempt_at = timezone.now() + _delay(_RETRY_DELAYS, payout.attempts)
    payout.save()
    logger.warning(
        "Reversement %s (order %s) : échec de l'envoi %s, relance prévue",
        payout.id,
        payout.order_id,
        payout.attempts,
    )


def _fail(payout, error):
    payout.status = Payout.STATUS_FAILED
    payout.last_error = error[:500]
    payout.next_attempt_at = None
    payout.alerted_at = timezone.now()
    payout.save()
    logger.error(
        "Reversement %s (%s, order %s) échoué après %s envoi(s) — relance manuelle requise "
        "depuis l'admin",
        payout.id,
        payout.kind,
        payout.order_id,
        payout.attempts,
    )


# --- Suivi -------------------------------------------------------------------------------


def refresh_payout(payout_id):
    """Interroge le fournisseur sur un reversement `submitted`. Renvoie `True` si son issue
    est désormais connue."""
    payout = Payout.objects.get(pk=payout_id)
    if payout.status != Payout.STATUS_SUBMITTED or not payout.provider_reference:
        return False
    txn = payout.transactions.filter(status="pending").first()
    if txn is None:
        return False

    # Toujours le fournisseur qui a traité CE reversement, même si PAYMENT_PROVIDER a changé.
    error = result = None
    try:
        result = get_payment_client(payout.provider or None).verify_transfer(
            payout.provider_reference
        )
    except PaymentProviderError as exc:
        error = exc

    with transaction.atomic():
        locked = _lock_live_attempt(txn.pk)
        if locked is None:
            txn.refresh_from_db()
            if (
                result is not None
                and result.status == STATUS_SUCCESSFUL
                and txn.status == "failed"
            ):
                # Tentative close à la main pendant la vérification, alors qu'elle a abouti.
                _record_late_result(txn.pk, result)
            return False
        payout, txn = locked
        txn.reconciliation_attempts = min(txn.reconciliation_attempts + 1, 1000)
        if error is not None:
            logger.warning(
                "Reversement %s : vérification impossible (essai %s) : %s",
                payout.id,
                txn.reconciliation_attempts,
                error,
            )
            txn.save(update_fields=["reconciliation_attempts"])
            payout.next_attempt_at = timezone.now() + _delay(
                _VERIFY_DELAYS, txn.reconciliation_attempts
            )
            payout.save()
            return False
        _apply_status(payout, txn, result)
        return payout.status != Payout.STATUS_SUBMITTED


def blocked_payouts():
    """Reversements qui attendent un humain : échecs définitifs, envois à l'issue inconnue ou
    sans confirmation depuis trop longtemps."""
    now = timezone.now()
    return Payout.objects.filter(
        Q(status=Payout.STATUS_FAILED)
        | Q(
            status=Payout.STATUS_SUBMITTED,
            provider_reference="",
            submitted_at__lt=now - timedelta(minutes=IN_FLIGHT_MINUTES),
        )
        | Q(
            status=Payout.STATUS_SUBMITTED,
            submitted_at__lt=now
            - timedelta(minutes=settings.PAYOUT_STUCK_ALERT_MINUTES),
        )
    )


def held_payouts():
    """Reversements en attente d'un compte de paiement ou de la réouverture d'un opérateur."""
    return Payout.objects.filter(status=Payout.STATUS_REQUESTED).exclude(hold_reason="")


def alert_stuck_payouts():
    """Alerte (log ERROR, donc Sentry) sur les envois bloqués, au plus une fois par jour et
    par reversement, et sur les fonds en attente depuis plus d'une semaine, au plus une fois
    par semaine. Les `failed` ont déjà alerté au moment de l'échec."""
    now = timezone.now()

    def not_alerted_since(limit):
        return Q(alerted_at__isnull=True) | Q(alerted_at__lt=limit)

    alerted = 0
    stuck = blocked_payouts().filter(
        not_alerted_since(now - timedelta(hours=_ALERT_REPEAT_HOURS)),
        status=Payout.STATUS_SUBMITTED,
    )
    for payout in stuck:
        logger.error(
            "Reversement %s (order %s) bloqué en 'submitted' depuis %s, %s — intervention "
            "manuelle requise",
            payout.id,
            payout.order_id,
            payout.submitted_at,
            (
                "toujours sans confirmation du fournisseur"
                if payout.provider_reference
                else "sans référence fournisseur (issue inconnue)"
            ),
        )
        alerted += _mark_alerted(payout, now)

    week_ago = now - timedelta(days=_HELD_ALERT_DAYS)
    for payout in held_payouts().filter(
        not_alerted_since(week_ago), created_at__lt=week_ago
    ):
        logger.error(
            "Reversement %s (order %s) en attente depuis plus de %s jours : %s",
            payout.id,
            payout.order_id,
            _HELD_ALERT_DAYS,
            payout.get_hold_reason_display(),
        )
        alerted += _mark_alerted(payout, now)
    return alerted


def _mark_alerted(payout, now):
    return Payout.objects.filter(pk=payout.pk).update(alerted_at=now)


# --- Interventions -----------------------------------------------------------------------


def release_held_payouts(user_id):
    """Le bénéficiaire vient d'activer un compte de paiement : ses reversements en attente
    (jamais envoyés) partent dessus. Ceux déjà envoyés ne changent pas de destination.
    """
    account = default_payout_account(user_id)
    if account is None:
        return 0
    with transaction.atomic():
        held = list(
            Payout.objects.select_for_update()
            .filter(beneficiary_id=user_id, status=Payout.STATUS_REQUESTED)
            .exclude(hold_reason="")
            # Un remboursement ne dépend d'aucun compte de paiement.
            .exclude(kind="refund")
        )
        for payout in held:
            payout.payout_account = account
            payout.next_attempt_at = None
            payout.save()
            _enqueue(payout.pk)
    return len(held)


def relaunch_payout(payout_id, actor, confirmed_not_sent=False):
    """
    Relance manuelle. Un échec certain se relance directement. S'il existe un doute
    (`uncertain`, ou envoi `submitted` bloqué), l'opérateur doit attester avoir vérifié chez
    le fournisseur qu'aucun virement n'a abouti (`confirmed_not_sent`). L'attestation ne
    suffit pas si le fournisseur, réinterrogé, dit le contraire.
    """
    checked = _known_references(payout_id)
    if confirmed_not_sent:
        _refuse_if_alive(payout_id, checked)

    with transaction.atomic():
        payout = Payout.objects.select_for_update().get(pk=payout_id)
        if _known_references(payout_id) != checked:
            raise PayoutError("Ce reversement a changé d'état entre-temps")
        if payout.status == Payout.STATUS_SUBMITTED:
            grace = (
                settings.PAYOUT_STUCK_ALERT_MINUTES
                if payout.provider_reference
                else IN_FLIGHT_MINUTES
            )
            if payout.submitted_at > timezone.now() - timedelta(minutes=grace):
                raise PayoutError("Envoi peut-être encore en cours, réessaie plus tard")
        elif payout.status != Payout.STATUS_FAILED:
            raise PayoutError("Seul un reversement échoué ou bloqué peut être relancé")

        unlinked = _unlinked_live_transactions(payout).select_for_update()
        if any(txn.status == "successful" for txn in unlinked):
            raise PayoutError("Un virement réussi existe déjà pour cette commande")
        doubtful = (
            payout.status == Payout.STATUS_SUBMITTED or payout.uncertain or unlinked
        )
        if doubtful and not confirmed_not_sent:
            raise PayoutError(
                "Vérifie d'abord chez le fournisseur qu'aucun virement n'est parti"
            )
        for txn in [
            *unlinked,
            *payout.transactions.select_for_update().filter(status="pending"),
        ]:
            txn.status = "failed"
            txn.payout = payout
            txn.raw_response = {
                "previous": txn.raw_response,
                "declared_not_sent_by": str(actor.pk),
            }
            txn.save(update_fields=["status", "payout", "raw_response"])

        # Le compte a pu être corrigé depuis (numéro refusé) : on prend l'actuel.
        if payout.kind != "refund":
            payout.payout_account = (
                default_payout_account(payout.beneficiary_id) or payout.payout_account
            )
        payout.status = Payout.STATUS_REQUESTED
        payout.attempts = 0
        payout.uncertain = False
        payout.provider_reference = ""
        payout.hold_reason = ""
        payout.next_attempt_at = None
        payout.alerted_at = None
        payout.save()
        _enqueue(payout.pk)
    logger.info("Reversement %s relancé par %s", payout.id, actor.pk)
    return payout


def can_record_manual_refund(payout):
    return payout.kind == "refund" and payout.status == Payout.STATUS_FAILED


def record_manual_refund(
    payout_id, actor, *, reference, note, confirmed_not_sent=False
):
    """Enregistre un remboursement fait hors de l'application (numéro de l'acheteur refusé ou
    inconnu). Aucun virement n'est envoyé. Sans cette issue, la commande resterait
    « remboursement en cours » pour toujours. S'il existe un doute sur un envoi passé
    (`uncertain`), même attestation que pour une relance."""
    checked = _known_references(payout_id)
    _refuse_if_alive(payout_id, checked)
    with transaction.atomic():
        payout = Payout.objects.select_for_update().get(pk=payout_id)
        if _known_references(payout_id) != checked:
            raise PayoutError("Ce remboursement a changé d'état entre-temps")
        if payout.uncertain and not confirmed_not_sent:
            raise PayoutError(
                "Vérifie d'abord chez le fournisseur qu'aucun virement n'est parti"
            )
        if not can_record_manual_refund(payout):
            raise PayoutError("Seul un remboursement échoué se déclare fait à la main")
        if PaymentTransaction.objects.filter(_with_reference(reference)).exists():
            raise PayoutError(
                "Cette référence est déjà utilisée par une autre transaction"
            )
        txn = PaymentTransaction(
            order_id=payout.order_id,
            payout=payout,
            transaction_type="refund",
            idempotency_key=f"{payout.idempotency_key}:manual",
            provider_reference=reference,
            amount=payout.amount,
        )
        raw = {"manual": True, "note": note, "recorded_by": str(actor.pk)}
        payout.provider_reference = reference
        _apply_status(
            payout,
            txn,
            ProviderResult(
                provider_reference=reference, status=STATUS_SUCCESSFUL, raw=raw
            ),
        )
    logger.warning(
        "Remboursement %s déclaré fait hors application par %s (référence %s)",
        payout_id,
        actor.pk,
        reference,
    )


def _known_references(payout_id):
    """(fournisseur, référence) de TOUS les virements connus de ce reversement. Une réponse
    tardive n'est inscrite que sur sa tentative (`_record_late_result`)."""
    payout = Payout.objects.get(pk=payout_id)
    pairs = {(payout.provider, payout.provider_reference)}
    pairs.update(payout.transactions.values_list("provider", "provider_reference"))
    return {(provider, reference) for provider, reference in pairs if reference}


def _refuse_if_alive(payout_id, references):
    """Réinterroge le fournisseur (hors transaction) sur chaque virement connu avant de clore
    ou de relancer à la main. Fournisseur injoignable ou transfert introuvable :
    l'attestation humaine fait foi."""
    for provider, reference in references:
        try:
            result = get_payment_client(provider or None).verify_transfer(reference)
        except PaymentProviderError:
            continue
        if result.status == STATUS_SUCCESSFUL:
            refresh_payout(payout_id)
            # Échec annoncé puis démenti : plus de relance simple, et le transfert devient
            # rattachable (`can_attach_transfer`).
            Payout.objects.filter(pk=payout_id, status=Payout.STATUS_FAILED).update(
                uncertain=True
            )
            raise PayoutError(
                f"Le fournisseur indique que le virement {reference} a abouti"
            )
        if result.status != STATUS_FAILED:
            raise PayoutError(
                f"Le virement {reference} est toujours en cours chez le fournisseur"
            )


def can_attach_transfer(payout):
    """Un transfert se rattache à un envoi sans référence, ou à un échec incertain dont on
    découvre qu'il a en fait été payé."""
    if payout.status == Payout.STATUS_SUBMITTED:
        return not payout.provider_reference
    return payout.status == Payout.STATUS_FAILED and payout.uncertain


def _own_transactions(payout):
    """Tentatives de ce reversement, et virements de l'ancien système pour la même commande
    qui n'ont été rattachés à aucun reversement."""
    return PaymentTransaction.objects.filter(
        Q(payout=payout)
        | Q(
            payout__isnull=True,
            order_id=payout.order_id,
            transaction_type=_TRANSACTION_TYPES[payout.kind],
        )
    )


def _with_reference(provider_reference):
    # `external_ref` : les anciens reversements y stockaient la référence du fournisseur.
    return Q(provider_reference=provider_reference) | Q(external_ref=provider_reference)


def fetch_transfer_to_attach(payout, provider_reference, attested=False):
    """Relit chez le fournisseur un transfert à rattacher et vérifie que c'est bien celui de
    ce reversement : même montant et même référence marchande. Si le fournisseur ne renvoie
    pas cette dernière, l'opérateur doit attester l'avoir contrôlée (`attested`) : deux
    commandes au même prix sont courantes."""
    if not can_attach_transfer(payout):
        raise PayoutError("Ce reversement n'attend aucune référence fournisseur")
    own = _own_transactions(payout)
    if (
        PaymentTransaction.objects.filter(_with_reference(provider_reference))
        .exclude(pk__in=own.values("pk"))
        .exists()
    ):
        raise PayoutError("Cette référence est déjà utilisée par une autre transaction")
    try:
        result = get_payment_client(payout.provider or None).verify_transfer(
            provider_reference
        )
    except PaymentProviderError as exc:
        raise PayoutError("Transfert introuvable chez le fournisseur") from exc
    if result.amount != payout.amount:
        raise PayoutError("Le montant du transfert ne correspond pas")
    if payout.status == Payout.STATUS_FAILED and result.status != STATUS_SUCCESSFUL:
        raise PayoutError("Ce transfert n'a pas abouti chez le fournisseur")
    # La première tentative (et l'ancien système) envoie la clé du reversement telle quelle.
    expected = {payout.idempotency_key} | set(
        own.exclude(idempotency_key=None).values_list("idempotency_key", flat=True)
    )
    if result.merchant_reference:
        if result.merchant_reference not in expected:
            raise PayoutError("Ce transfert correspond à une autre opération")
    elif not attested:
        raise PayoutError(
            "Le fournisseur n'indique pas la référence marchande : contrôle dans son "
            f"tableau de bord que c'est {' ou '.join(sorted(expected))}, puis coche la case"
        )
    return result


def attach_transfer(payout_id, provider_reference, result, actor):
    """Rattache un transfert contrôlé par `fetch_transfer_to_attach`."""
    with transaction.atomic():
        payout = Payout.objects.select_for_update().get(pk=payout_id)
        if not can_attach_transfer(payout):
            raise PayoutError("Ce reversement a changé d'état entre-temps")
        own = _own_transactions(payout).select_for_update()
        txn = (
            own.filter(_with_reference(provider_reference)).first()
            or own.filter(payout=payout, status="pending").first()
            or own.filter(
                payout=payout, provider_reference="", external_ref__isnull=True
            ).first()
        )
        if txn is None:
            # Virement parti sans laisser aucune ligne (crash de l'ancien système).
            phone_number, operator = _destination(payout) or ("", "")
            txn = PaymentTransaction(
                order_id=payout.order_id,
                transaction_type=_TRANSACTION_TYPES[payout.kind],
                provider=payout.provider or get_payment_client().name,
                amount=payout.amount,
                channel=operator,
                phone_number=phone_number,
            )
        txn.payout = payout
        txn.provider_reference = payout.provider_reference = provider_reference
        payout.last_error = ""
        # Si ce transfert a échoué, un humain décide de la suite.
        payout.uncertain = True
        _apply_status(payout, txn, result)
    logger.info(
        "Reversement %s : transfert %s rattaché par %s",
        payout_id,
        provider_reference,
        actor.pk,
    )
