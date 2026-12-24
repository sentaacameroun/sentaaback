"""Inscription, connexion et changement d'email (SPEC-05)."""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q

from users.services.otpservice import OTPService

User = get_user_model()


def delete_pending(accounts):
    """Supprime des inscriptions non vérifiées et renvoie leur nombre."""
    with transaction.atomic():
        # Verrou : un compte activé entre la lecture et la suppression serait effacé.
        ids = list(accounts.select_for_update().values_list("pk", flat=True))
        User.objects.filter(pk__in=ids).delete()
    return len(ids)


def register_account(**fields):
    """
    Crée un compte inutilisable tant que son email n'est pas vérifié (R-49). Il remplace les
    inscriptions non vérifiées au même email ou numéro : sans preuve, elles ne réservent rien.
    """
    with transaction.atomic():
        delete_pending(
            User.objects.pending().filter(
                Q(email=fields["email"]) | Q(phone_number=fields["phone_number"])
            )
        )
        return User.objects.create_user(
            **fields, is_active=False, registration_pending=True
        )


def send_login_code(email):
    # Un compte désactivé par le staff ne reçoit pas de code, comme un compte inexistant.
    known = User.objects.filter(
        Q(is_active=True) | Q(registration_pending=True), email=email
    ).exists()
    OTPService.generate_otp(email, channel="email", deliver=known)


def log_in(email, code):
    """
    Renvoie le membre si le code est bon, sinon `None`. Le premier code juste active
    l'inscription ; il ne réactive jamais un compte désactivé par le staff.
    """
    if not OTPService.verify_otp(email, code):
        return None
    User.objects.pending().filter(email=email).update(
        is_active=True, registration_pending=False
    )
    return User.objects.filter(email=email, is_active=True).first()


def _email_change_purpose(user):
    # Propre au membre : ce code n'ouvre aucun compte et ne sert à personne d'autre.
    return f"email_change:{user.pk}"


def send_email_change_code(user, new_email):
    OTPService.generate_otp(
        new_email,
        channel="email",
        purpose=_email_change_purpose(user),
        email_label="de changement d'email",
    )


def change_email(user, new_email, code):
    """Remplace l'email si le code envoyé à la nouvelle adresse est bon (R-54)."""
    from users.tasks import send_email_changed_alert

    if not OTPService.verify_otp(new_email, code, purpose=_email_change_purpose(user)):
        return False
    old_email = user.email
    with transaction.atomic():
        delete_pending(User.objects.pending().filter(email=new_email))
        user.email = new_email
        user.save(update_fields=["email"])
        if old_email:
            # L'email ouvre le compte : l'ancienne adresse est prévenue en cas de vol.
            transaction.on_commit(
                lambda: send_email_changed_alert.delay(old_email), robust=True
            )
    return True
