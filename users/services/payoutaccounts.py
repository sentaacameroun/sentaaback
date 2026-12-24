"""Comptes de paiement des vendeurs et livreurs (SPEC-02) : vérification et activation."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from notifications.tasks import send_push_notification_task
from users.models import PayoutAccount
from users.services.otpservice import OTPService


class AccountNotVerified(Exception):
    """Un compte non vérifié ne peut pas recevoir d'argent."""


class MissingEmail(Exception):
    """Le code part par email et le membre n'en a pas."""


def _channel():
    return "sms" if settings.PAYOUT_ACCOUNT_CODE_CHANNEL == "sms" else "email"


def _code_recipient(account):
    if _channel() == "sms":
        return str(account.msisdn)
    if not account.user.email:
        raise MissingEmail
    return account.user.email


def _otp_purpose(account):
    # Propre à CE compte : un code de connexion envoyé au même destinataire ne peut pas valider
    # un compte de paiement, et un code de compte de paiement ne permet pas de se connecter.
    return f"payout_account:{account.pk}"


def send_verification_code(account):
    OTPService.generate_otp(
        _code_recipient(account),
        channel=_channel(),
        purpose=_otp_purpose(account),
        message="Senta'a : code pour recevoir tes paiements sur ce numéro : {otp}. "
        "Ne le communique à personne.",
        # Le numéro figure dans l'email : dernière occasion de repérer une faute de frappe.
        email_label=(
            f"pour recevoir vos paiements sur {account.get_operator_display()} "
            f"{account.msisdn.as_international}"
        ),
    )


def verify_account(account, code):
    """Valide le code reçu, puis active le compte. `False` si le code est invalide."""
    if not OTPService.verify_otp(
        _code_recipient(account), code, purpose=_otp_purpose(account)
    ):
        return False
    with transaction.atomic():
        PayoutAccount.objects.filter(pk=account.pk, verified_at__isnull=True).update(
            verified_at=timezone.now(),
            verified_by=_channel(),
        )
        activate_account(account)
    return True


def activate_account(account):
    """Fait de `account` le compte actif et débloque les reversements en attente."""
    from escrow.services.payouts import release_held_payouts

    with transaction.atomic():
        # Verrou sur l'utilisateur : deux activations concurrentes sont sérialisées.
        get_user_model().objects.select_for_update().get(pk=account.user_id)
        account.refresh_from_db()
        if account.verified_at is None:
            raise AccountNotVerified
        if not account.is_default:
            PayoutAccount.objects.filter(user_id=account.user_id).update(
                is_default=False
            )
            account.is_default = True
            account.save(update_fields=["is_default"])
            # Prévient le titulaire si quelqu'un d'autre a changé sa destination.
            user_id = account.user_id
            transaction.on_commit(
                lambda: send_push_notification_task.delay(
                    user_id=user_id,
                    title="Compte de paiement modifié",
                    body="Si ce n'est pas toi, contacte le support tout de suite",
                    data={"type": "payout_account"},
                ),
                robust=True,
            )
        release_held_payouts(account.user_id)
