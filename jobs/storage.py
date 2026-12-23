"""Stockage privé des CV (SPEC-06 lot 1, R-56).

Les CV ne vont plus sur le stockage `default`, servi publiquement par nginx sous `/media/`.
Ils vont sur le stockage `STORAGES["private"]` :

- en staging et en prod, un bucket privé compatible S3 (Cloudflare R2, décision 1 de
  SPEC-06) dont l'URL est signée et expire après `PRIVATE_FILE_URL_TTL_SECONDS` ;
- en dev et en tests, `PrivateFileSystemStorage` : un dossier hors de `MEDIA_ROOT`, jamais
  servi par nginx, dont l'URL pointe vers une vue Django protégée par un jeton signé qui
  expire après le même délai. Le contrat de l'API est donc identique dans les deux cas.

`JobApplication.cv_file` reçoit `get_private_storage` : la migration référence ce callable,
pas le backend, et `private_storage` relit `STORAGES` quand le réglage change (tests).
"""

import os

from django.conf import settings
from django.core import signing
from django.core.files.storage import FileSystemStorage
from django.core.files.storage import storages
from django.core.signals import setting_changed
from django.dispatch import receiver
from django.urls import reverse
from django.utils.functional import LazyObject
from django.utils.functional import empty

PRIVATE_STORAGE_ALIAS = "private"
_SIGNING_SALT = "jobs.private-file"


def sign_private_file_name(name):
    return signing.dumps(name, salt=_SIGNING_SALT)


def unsign_private_file_name(token):
    """Renvoie le nom de fichier signé, ou lève `signing.BadSignature` (expiré inclus)."""
    return signing.loads(
        token, salt=_SIGNING_SALT, max_age=settings.PRIVATE_FILE_URL_TTL_SECONDS
    )


class PrivateFileSystemStorage(FileSystemStorage):
    """Repli local du stockage privé, pour le dev et les tests uniquement.

    Hors `DEBUG`, le check `jobs.E001` exige un bucket : ce dossier n'est sur aucun volume
    Docker et n'est pas couvert par les sauvegardes.
    """

    def __init__(self, location=None, **kwargs):
        kwargs.pop("base_url", None)
        super().__init__(location=location, **kwargs)

    # Relu à chaque accès (pas de cache) : les tests redirigent `PRIVATE_MEDIA_ROOT` vers
    # un dossier temporaire par test.
    @property
    def base_location(self):
        return self._value_or_setting(self._location, settings.PRIVATE_MEDIA_ROOT)

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):
        return reverse(
            "job-private-file", kwargs={"token": sign_private_file_name(name)}
        )


def is_private_storage_signed_remote():
    """Vrai si `STORAGES["private"]` pointe vers un bucket S3 (et non le repli local)."""
    backend = settings.STORAGES.get(PRIVATE_STORAGE_ALIAS, {}).get("BACKEND", "")
    return backend == "storages.backends.s3boto3.S3Boto3Storage"


class _PrivateStorage(LazyObject):
    def _setup(self):
        self._wrapped = storages[PRIVATE_STORAGE_ALIAS]


private_storage = _PrivateStorage()


def get_private_storage():
    return private_storage


@receiver(setting_changed)
def _reset_private_storage(setting, **kwargs):
    if setting == "STORAGES":
        private_storage._wrapped = empty
