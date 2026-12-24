from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from notifications.emails import send_templated_email
from users.models import User
from users.services.accounts import delete_pending


@shared_task
def purge_unverified_accounts():
    """Supprime les inscriptions dont l'email n'a jamais été vérifié (SPEC-05, R-49)."""
    limit = timezone.now() - timedelta(hours=settings.REGISTRATION_PENDING_HOURS)
    return delete_pending(User.objects.pending().filter(date_joined__lt=limit))


@shared_task
def send_email_changed_alert(old_email):
    send_templated_email(
        subject="Senta'a — L'email de votre compte a changé",
        template_name="email_changed.html",
        context={},
        to=old_email,
    )


@shared_task
def send_account_deletion_notice(email, deletion_date):
    send_templated_email(
        subject="Senta'a — Suppression de votre compte",
        template_name="account_deletion.html",
        context={"deletion_date": deletion_date},
        to=email,
    )
