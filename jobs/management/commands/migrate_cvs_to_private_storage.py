"""Déplace les CV du volume `media` (public) vers le stockage privé (SPEC-06 lot 1, R-56).

Idempotente : un CV déjà présent dans le stockage privé n'est pas recopié, une relance
après interruption reprend là où elle s'est arrêtée. Sans option, la commande copie et
laisse les originaux ; `--delete-source` supprime chaque original une fois sa copie
vérifiée (même taille) ; `--purge-orphans` supprime aussi les fichiers de `cvs/` qu'aucune
candidature ne référence plus (candidatures supprimées). `--dry-run` n'écrit rien.

Usage en prod, une fois le bucket configuré :

    python manage.py migrate_cvs_to_private_storage --dry-run
    python manage.py migrate_cvs_to_private_storage
    python manage.py migrate_cvs_to_private_storage --delete-source --purge-orphans
"""

import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from jobs.models import JobApplication
from jobs.storage import get_private_storage

CV_PREFIX = "cvs"


class Command(BaseCommand):
    help = "Copie les CV du volume media public vers le stockage privé (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--delete-source",
            action="store_true",
            help="Supprime l'original du volume media une fois sa copie vérifiée.",
        )
        parser.add_argument(
            "--purge-orphans",
            action="store_true",
            help="Supprime les fichiers de media/cvs/ qu'aucune candidature ne référence.",
        )

    def handle(self, *args, dry_run, delete_source, purge_orphans, **options):
        source = FileSystemStorage(location=settings.MEDIA_ROOT)
        target = get_private_storage()
        stats = dict.fromkeys(
            ("copied", "already_private", "missing", "deleted", "orphans_deleted"), 0
        )
        errors = 0
        referenced = set()

        applications = (
            JobApplication.objects.exclude(cv_file="")
            .exclude(cv_file__isnull=True)
            .only("pk", "cv_file")
        )
        for application in applications.iterator():
            name = application.cv_file.name
            referenced.add(name)
            in_source = source.exists(name)

            if target.exists(name):
                stats["already_private"] += 1
            elif not in_source:
                stats["missing"] += 1
                self.stderr.write(f"Introuvable (ni media ni privé) : {name}")
                continue
            elif dry_run:
                stats["copied"] += 1
                continue
            else:
                with source.open(name, "rb") as handle:
                    saved = target.save(name, handle)
                if saved != name:
                    JobApplication.objects.filter(pk=application.pk).update(
                        cv_file=saved
                    )
                    name = saved
                stats["copied"] += 1

            if in_source and delete_source:
                if target.size(name) != source.size(application.cv_file.name):
                    errors += 1
                    self.stderr.write(
                        f"Tailles différentes, original conservé : {name}"
                    )
                    continue
                if not dry_run:
                    source.delete(application.cv_file.name)
                stats["deleted"] += 1

        if purge_orphans:
            for name in self._walk(source, CV_PREFIX):
                if name in referenced:
                    continue
                if not dry_run:
                    source.delete(name)
                stats["orphans_deleted"] += 1

        prefix = "[dry-run] " if dry_run else ""
        self.stdout.write(
            prefix + ", ".join(f"{key}={value}" for key, value in stats.items())
        )
        if errors:
            raise CommandError(f"{errors} CV n'ont pas pu être vérifiés.")

    def _walk(self, storage, path):
        if not storage.exists(path):
            return
        directories, files = storage.listdir(path)
        for filename in files:
            yield os.path.join(path, filename)
        for directory in directories:
            yield from self._walk(storage, os.path.join(path, directory))
