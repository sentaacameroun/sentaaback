import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.db.models import Q
from django.utils import timezone

from escrow.models import Order
from jobs.models import JobApplication
from jobs.models import JobOffer
from marketplace.models import Listing
from notifications.emails import send_application_reminder
from notifications.emails import send_newsletter
from notifications.emails import send_payment_reminder
from notifications.emails import send_reception_reminder
from notifications.services.push import send_push
from users.models import User

logger = logging.getLogger(__name__)


@shared_task
def send_push_notification_task(user_id, title, body, data=None):
    """Point d'entrée unique pour l'envoi d'un push.

    Le service `notifications.services.push.send_push` ne doit jamais être appelé
    directement de façon synchrone (voir .claude/rules/push-notifications.md) : tout
    déclenchement passe par `.delay(...)` sur cette tâche, idéalement depuis
    `transaction.on_commit(...)` pour ne jamais notifier avant que la transaction métier ne
    soit validée en base.
    """
    try:
        user = User.objects.get(pk=user_id, is_active=True)
    except User.DoesNotExist:
        logger.warning(
            "send_push_notification_task: utilisateur %s introuvable ou inactif",
            user_id,
        )
        return 0
    return send_push(user, title, body, data=data)


def _past_half_delay(status, delay):
    """Commandes dans `status` ayant dépassé la moitié de leur délai, avant l'échéance
    (`Order.deadline_at`, fixée par OrderLifecycleService)."""
    now = timezone.now()
    return Order.objects.filter(
        status=status, deadline_at__gt=now, deadline_at__lte=now + delay / 2
    ).select_related("buyer", "listing")


def _remind(order, field, *, user_id, title, body):
    setattr(order, field, timezone.now())
    order.save(update_fields=[field])
    transaction.on_commit(
        lambda: send_push_notification_task.delay(
            user_id=user_id,
            title=title,
            body=body,
            data={"type": "order", "id": str(order.id)},
        )
    )


@shared_task
def check_pending_escrow_payments():
    """Rappel à l'acheteur, à mi-délai avant l'annulation d'une commande non payée."""
    count = 0
    for order in _past_half_delay(
        "pending", timedelta(minutes=settings.ORDER_PAYMENT_MINUTES)
    ).filter(payment_reminder_sent_at__isnull=True):
        try:
            send_payment_reminder(order)
        except Exception:
            logger.exception("Échec envoi rappel paiement pour order %s", order.id)
            continue
        # En plus de l'email existant, jamais à la place (voir /push-reminders-integration).
        _remind(
            order,
            "payment_reminder_sent_at",
            user_id=order.buyer_id,
            title="Rappel de paiement",
            body="Ta commande est en attente de paiement",
        )
        count += 1
    return count


@shared_task
def check_pending_shipments():
    """Rappel au vendeur, à mi-délai avant le remboursement d'une commande non expédiée."""
    count = 0
    for order in _past_half_delay(
        "paid_escrow", timedelta(hours=settings.ORDER_SHIPPING_HOURS)
    ).filter(shipping_reminder_sent_at__isnull=True):
        _remind(
            order,
            "shipping_reminder_sent_at",
            user_id=order.listing.seller_id,
            title="Commande à expédier",
            body="Une commande payée attend toujours son expédition",
        )
        count += 1
    return count


@shared_task
def check_pending_reception_confirmations():
    """Rappel à l'acheteur, à mi-délai avant la libération automatique des fonds. Seulement
    à partir de `delivered` : avant, il ne peut pas encore confirmer."""
    count = 0
    for order in _past_half_delay(
        "delivered", timedelta(hours=settings.ORDER_RECEPTION_HOURS)
    ).filter(reception_reminder_sent_at__isnull=True):
        try:
            send_reception_reminder(order)
        except Exception:
            logger.exception("Échec envoi rappel réception pour order %s", order.id)
            continue
        # En plus de l'email existant, jamais à la place (voir /push-reminders-integration).
        _remind(
            order,
            "reception_reminder_sent_at",
            user_id=order.buyer_id,
            title="Rappel de réception",
            body="Confirme la réception de ta commande",
        )
        count += 1
    return count


@shared_task
def check_pending_job_applications():
    threshold = timezone.now() - timedelta(days=settings.APPLICATION_REMINDER_DAYS)
    job_offers = (
        JobOffer.objects.filter(
            recruiter__is_active=True,
            applications__status="pending",
            applications__reminder_sent_at__isnull=True,
            applications__applied_at__lt=threshold,
        )
        .annotate(
            pending_count=Count(
                "applications",
                filter=Q(
                    applications__status="pending",
                    applications__reminder_sent_at__isnull=True,
                ),
            )
        )
        .distinct()
        .select_related("recruiter")
    )
    count = 0
    for job_offer in job_offers:
        try:
            send_application_reminder(job_offer, job_offer.pending_count)
        except Exception:
            logger.exception(
                "Échec envoi rappel candidatures pour job %s", job_offer.id
            )
            continue
        JobApplication.objects.filter(
            job=job_offer,
            status="pending",
            reminder_sent_at__isnull=True,
            applied_at__lt=threshold,
        ).update(reminder_sent_at=timezone.now())
        # En plus de l'email existant, jamais à la place (voir /push-reminders-integration).
        # Rappel agrégé au niveau de l'offre (plusieurs candidatures possibles) : le
        # destinataire est le recruteur, pas un candidat — type "job_offer", pas
        # "job_application" (réservé aux événements liés à une candidature précise).
        transaction.on_commit(
            lambda job_offer=job_offer: send_push_notification_task.delay(
                user_id=job_offer.recruiter_id,
                title="Candidatures en attente",
                body=f"Candidatures en attente pour {job_offer.title}",
                data={"type": "job_offer", "id": str(job_offer.id)},
            )
        )
        count += 1
    return count


@shared_task
def send_weekly_newsletter():
    since = timezone.now() - timedelta(days=7)
    listings = list(
        Listing.objects.filter(Listing.ON_SALE, created_at__gte=since).order_by(
            "-created_at"
        )[:10]
    )
    job_offers = list(
        JobOffer.objects.filter(JobOffer.PUBLISHED, created_at__gte=since).order_by(
            "-created_at"
        )[:10]
    )

    if not listings and not job_offers:
        return 0

    # email est maintenant NULL (pas "") quand absent, pour autoriser plusieurs comptes sans
    # email sous la contrainte unique (users/models.py) — exclude(email='') ne les filtrerait
    # plus, d'où le exclude(email__isnull=True) explicite en plus.
    recipients = (
        User.objects.filter(is_active=True, newsletter_opt_in=True)
        .exclude(email="")
        .exclude(email__isnull=True)
    )
    count = 0
    for user in recipients:
        try:
            send_newsletter(user, listings, job_offers)
        except Exception:
            logger.exception("Échec envoi newsletter à %s", user.id)
            continue
        count += 1
    return count
