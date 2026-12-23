"""
Reprise des reversements antérieurs à SPEC-02 : chaque reversement passé (ou dû) devient un
`Payout`, pour qu'un seul mécanisme les suive tous.

Aucun n'est rejoué automatiquement : seuls les transferts `pending` sont encore VÉRIFIÉS. Un
reversement échoué, ou dû mais sans aucune trace (crash entre la clôture et l'appel, R-15 et
R-16), arrive en `failed`, visible dans l'admin, et ne repart que sur décision humaine.
"""

import logging

from django.db import migrations
from django.utils import timezone

logger = logging.getLogger(__name__)

CHECK_FIRST = (
    "Antérieur à SPEC-02 : vérifier chez le fournisseur qu'aucun virement n'est parti avant "
    "de relancer."
)


def _create(apps, *, key, order, kind, transaction_type, beneficiary_id, amount):
    Payout = apps.get_model("escrow", "Payout")
    PaymentTransaction = apps.get_model("escrow", "PaymentTransaction")
    rows = PaymentTransaction.objects.filter(
        order=order, transaction_type=transaction_type, payout__isnull=True
    ).order_by("created_at")
    failed = rows.filter(status="failed")
    # Avant les clés d'idempotence, un double reversement était possible : une seule ligne
    # vivante peut être rattachée, les autres restent telles quelles dans le journal.
    live = (
        rows.filter(status="successful").first()
        or rows.filter(status="pending").first()
    )
    amount = live.amount if live else amount
    if amount <= 0:
        return

    # `uncertain` : l'ancien code notait `failed` un simple timeout, le virement a pu partir.
    fields = {"status": "failed", "uncertain": True, "last_error": CHECK_FIRST}
    if live is not None:
        fields = {
            "provider": live.provider,
            "provider_reference": live.external_ref or "",
            "submitted_at": live.created_at,
        }
        if live.status == "successful":
            fields.update(status="succeeded", completed_at=live.created_at)
        else:
            # Vérifié, mais jamais renvoyé si le fournisseur annonce un échec.
            fields.update(
                status="submitted", uncertain=True, next_attempt_at=timezone.now()
            )

    payout = Payout.objects.create(
        order=order,
        kind=kind,
        beneficiary_id=beneficiary_id,
        amount=amount,
        idempotency_key=key,
        attempts=rows.count(),
        **fields,
    )
    linked = list(failed.values_list("pk", flat=True))
    if live is not None:
        linked.append(live.pk)
        ignored = rows.exclude(status="failed").exclude(pk=live.pk).count()
        if ignored:
            logger.warning(
                "Reprise : %s autre(s) reversement(s) %s pour order %s, à vérifier",
                ignored,
                kind,
                order.pk,
            )
    PaymentTransaction.objects.filter(pk__in=linked).update(payout=payout)


def create_payouts(apps, schema_editor):
    Order = apps.get_model("escrow", "Order")
    Delivery = apps.get_model("logistics", "Delivery")
    PaymentTransaction = apps.get_model("escrow", "PaymentTransaction")

    def orders_with(transaction_type):
        return set(
            PaymentTransaction.objects.filter(
                transaction_type=transaction_type
            ).values_list("order_id", flat=True)
        )

    due = orders_with("withdraw") | set(
        Order.objects.filter(status="completed").values_list("pk", flat=True)
    )
    for order in Order.objects.filter(pk__in=due).select_related("listing"):
        _create(
            apps,
            key=f"release:{order.pk}",
            order=order,
            kind="seller",
            transaction_type="withdraw",
            beneficiary_id=order.listing.seller_id,
            amount=order.item_price - order.service_fee,
        )

    due = orders_with("courier_payout") | set(
        Delivery.objects.filter(status="delivered").values_list("order_id", flat=True)
    )
    for delivery in Delivery.objects.filter(order_id__in=due).select_related("order"):
        if delivery.courier_id is None:
            logger.warning("Reprise : livraison %s sans livreur, ignorée", delivery.pk)
            continue
        _create(
            apps,
            key=f"courier_payout:{delivery.pk}",
            order=delivery.order,
            kind="courier",
            transaction_type="courier_payout",
            beneficiary_id=delivery.courier_id,
            amount=delivery.order.shipping_fee,
        )

    to_check = (
        apps.get_model("escrow", "Payout").objects.filter(status="failed").count()
    )
    if to_check:
        logger.error(
            "Reprise : %s reversement(s) antérieur(s) à SPEC-02 à contrôler dans l'admin",
            to_check,
        )


class Migration(migrations.Migration):

    dependencies = [
        ("escrow", "0013_payout"),
        ("logistics", "0004_delivery_confirmation_attempts_and_more"),
    ]

    # Retour arrière : supprimer la table (0013) suffit, le journal n'est pas modifié.
    operations = [migrations.RunPython(create_payouts, migrations.RunPython.noop)]
