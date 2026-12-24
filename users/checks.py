"""Check Django de l'envoi des codes de connexion (SPEC-05).

Joué par `migrate` au démarrage du conteneur `web`. Avertissement et non erreur : sans SMTP
le reste de l'API fonctionne, mais plus personne ne peut s'inscrire ni se connecter.
"""

from django.conf import settings
from django.core.checks import Warning
from django.core.checks import register


@register("users")
def check_email_delivery(app_configs=None, **kwargs):
    if settings.DEBUG or not settings.EMAIL_BACKEND.endswith("console.EmailBackend"):
        return []
    return [
        Warning(
            "Les codes de connexion ne sont pas envoyés : ils sont écrits dans les logs.",
            hint="Renseigner EMAIL_HOST et les variables EMAIL_* dans le .env (voir "
            ".env.example).",
            id="users.W001",
        )
    ]
