"""
Checks Django de configuration des paiements (SPEC-03, R-24).

Ils tournent à chaque commande `manage.py` (dont `migrate`, joué par `entrypoint.sh` au
démarrage du conteneur `web`) : une erreur bloque donc le déploiement plutôt que de laisser
partir en prod un webhook sans vérification de signature.
"""

from django.conf import settings
from django.core.checks import Error
from django.core.checks import register

_WEBHOOK_SECRET_SETTING = {
    "notchpay": "NOTCHPAY_WEBHOOK_HASH",
    "kpay": "KPAY_WEBHOOK_SECRET",
}


@register("escrow")
def check_payment_configuration(app_configs=None, **kwargs):
    from escrow.services.providers import is_provider_enabled

    errors = []
    provider = settings.PAYMENT_PROVIDER

    if not is_provider_enabled(provider):
        errors.append(
            Error(
                f"PAYMENT_PROVIDER={provider!r} est inconnu ou désactivé.",
                hint="Utiliser PAYMENT_PROVIDER=notchpay, ou KPAY_ENABLED=true pour kpay.",
                id="escrow.E001",
            )
        )
        return errors

    secret_setting = _WEBHOOK_SECRET_SETTING.get(provider)
    if (
        secret_setting
        and not settings.DEBUG
        and not getattr(settings, secret_setting, "")
    ):
        errors.append(
            Error(
                f"{secret_setting} est vide alors que {provider} est le fournisseur actif "
                "et DEBUG=False : tous ses webhooks seraient refusés.",
                hint=f"Renseigner {secret_setting} (secret de signature du dashboard "
                f"{provider}) dans le .env.",
                id="escrow.E002",
            )
        )
    return errors
