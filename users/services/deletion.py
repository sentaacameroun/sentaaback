"""Demande de suppression de compte (SPEC-05, décision 6).

Le compte est désactivé tout de suite et le membre annule en se reconnectant
(`users.services.accounts.log_in`). L'effacement des données, après le délai, relève de
SPEC-06 lot 2 : il s'appuiera sur `User.deletion_requested_at`.
"""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from escrow.models import Order
from escrow.models import Payout
from logistics.models import Delivery
from marketplace.models import Listing
from users.services.sessions import close_sessions

User = get_user_model()

FINISHED_ORDERS = (
    Order.Status.COMPLETED,
    Order.Status.REFUNDED,
    Order.Status.CANCELLED,
)


class DeletionRefused(Exception):
    """Le membre a des engagements en cours. `commitments` : leur nombre par type."""

    def __init__(self, commitments):
        self.commitments = commitments
        super().__init__(str(commitments))


def _commitments(user):
    return {
        "orders": Order.objects.filter(Q(buyer=user) | Q(listing__seller=user))
        .exclude(status__in=FINISHED_ORDERS)
        .count(),
        "deliveries": Delivery.objects.filter(
            courier=user, status__in=("assigned", "picked_up", "in_transit")
        ).count(),
        # Un reversement échoué reste dû : le support doit d'abord le relancer.
        "payouts": Payout.objects.filter(beneficiary=user)
        .exclude(status__in=(Payout.STATUS_SUCCEEDED, Payout.STATUS_CANCELLED))
        .count(),
    }


def request_deletion(user):
    """Désactive le compte et renvoie la date de suppression. Lève `DeletionRefused`."""
    from users.tasks import send_account_deletion_notice

    now = timezone.now()
    deletion_date = now + timedelta(days=settings.ACCOUNT_DELETION_DAYS)
    with transaction.atomic():
        # Même verrou que la création d'une commande (marketplace/stock.py) : soit elle est
        # comptée ici, soit elle voit le vendeur inactif et échoue.
        list(
            Listing.objects.select_for_update(no_key=True)
            .filter(seller=user)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        commitments = _commitments(user)
        if any(commitments.values()):
            raise DeletionRefused(commitments)
        # `is_active=True` : ne transforme pas une désactivation par le staff, survenue
        # entre-temps, en suppression annulable par le membre.
        User.objects.filter(pk=user.pk, is_active=True).update(
            is_active=False, is_available=False, deletion_requested_at=now
        )
        close_sessions(user.pk)
        if user.email:
            transaction.on_commit(
                lambda: send_account_deletion_notice.delay(
                    user.email, f"{timezone.localtime(deletion_date):%d/%m/%Y}"
                ),
                robust=True,
            )
    return deletion_date
