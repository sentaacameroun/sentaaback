"""Check Django du stockage des CV (SPEC-06 lot 1, R-56).

Joué par `migrate` au démarrage du conteneur `web` (voir `escrow/checks.py`) : hors DEBUG,
un déploiement sans bucket privé échoue au lieu d'écrire les CV dans un dossier local que
ni un volume Docker ni les sauvegardes ne couvrent.
"""

from django.conf import settings
from django.core.checks import Error
from django.core.checks import register


@register("jobs")
def check_private_storage(app_configs=None, **kwargs):
    from jobs.storage import is_private_storage_signed_remote

    if settings.DEBUG or is_private_storage_signed_remote():
        return []
    return [
        Error(
            "Aucun bucket privé configuré pour les CV alors que DEBUG=False.",
            hint="Renseigner PRIVATE_STORAGE_BUCKET_NAME, PRIVATE_STORAGE_ENDPOINT_URL, "
            "PRIVATE_STORAGE_REGION_NAME, PRIVATE_STORAGE_ACCESS_KEY_ID et "
            "PRIVATE_STORAGE_SECRET_ACCESS_KEY dans le .env (voir .env.example).",
            id="jobs.E001",
        )
    ]
