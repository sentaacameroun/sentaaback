"""SPEC-06 lot 1 — CV hors de `/media/` public (R-56, R-59).

Sauf mention contraire, chaque test échoue sans le correctif : avant, le CV était sur le
stockage `default` (volume `media`, servi par nginx), son URL publique figurait dans la
représentation et il n'existait aucun endpoint contrôlé.
"""

import json
import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs
from urllib.parse import urlparse

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.test import override_settings
from rest_framework.test import APITestCase

from jobs.models import JobApplication
from jobs.models import JobOffer
from jobs.storage import get_private_storage
from users.models import User

PDF = b"%PDF-1.4 cv de test"
REPO_ROOT = Path(__file__).resolve().parent.parent

R2_STORAGE = {
    "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
    "OPTIONS": {
        "bucket_name": "sentaa-cvs",
        "endpoint_url": "https://0123456789abcdef.r2.cloudflarestorage.com",
        "region_name": "auto",
        "access_key": "test-key-id",
        "secret_key": "test-secret",
        "signature_version": "s3v4",
        "default_acl": None,
        "querystring_auth": True,
        "querystring_expire": 300,
        "file_overwrite": False,
        "custom_domain": None,
    },
}


def _user(phone, **extra):
    return User.objects.create_user(
        phone_number=phone, first_name="Prénom", last_name="Nom", **extra
    )


class PrivateCvBase(APITestCase):
    def setUp(self):
        self.recruiter_a = _user("+237690000001", is_recruiter=True)
        self.recruiter_b = _user("+237690000002", is_recruiter=True)
        self.applicant = _user("+237690000003")
        self.other_applicant = _user("+237690000004")
        self.job_a = JobOffer.objects.create(
            recruiter=self.recruiter_a, title="Dev", company_name="A"
        )
        self.job_b = JobOffer.objects.create(
            recruiter=self.recruiter_b, title="Ops", company_name="B"
        )

    def _apply(self, user=None, job=None):
        self.client.force_authenticate(user or self.applicant)
        response = self.client.post(
            "/api/job-applications/",
            {
                "job": (job or self.job_a).id,
                "cv_file": SimpleUploadedFile(
                    "cv.pdf", PDF, content_type="application/pdf"
                ),
                "message": "Motivé",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.client.force_authenticate(None)
        return JobApplication.objects.get(pk=response.data["id"])

    def _cv(self, application, user):
        self.client.force_authenticate(user)
        return self.client.get(f"/api/job-applications/{application.id}/cv/")


class CvAccessControlTests(PrivateCvBase):
    def test_anonymous_gets_401(self):
        application = self._apply()
        response = self.client.get(f"/api/job-applications/{application.id}/cv/")
        self.assertEqual(response.status_code, 401)

    def test_recruiter_of_another_offer_gets_403(self):
        application = self._apply()
        self.assertEqual(self._cv(application, self.recruiter_b).status_code, 403)

    def test_other_applicant_gets_403(self):
        application = self._apply()
        self.assertEqual(self._cv(application, self.other_applicant).status_code, 403)

    def test_recruiter_of_the_offer_downloads_the_cv(self):
        application = self._apply()
        response = self._cv(application, self.recruiter_a)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["expires_in"], 300)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.client.force_authenticate(None)
        download = self.client.get(response.data["url"])
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download.streaming_content), PDF)
        self.assertEqual(download["Cache-Control"], "private, no-store")

    def test_applicant_downloads_own_cv(self):
        application = self._apply()
        self.assertEqual(self._cv(application, self.applicant).status_code, 200)

    def test_recruiter_who_applied_elsewhere_reads_own_cv(self):
        # Un recruteur ne voit que les candidatures à SES offres dans la liste ; il doit
        # quand même pouvoir relire le CV qu'il a lui-même envoyé.
        application = self._apply(user=self.recruiter_a, job=self.job_b)
        self.assertEqual(self._cv(application, self.recruiter_a).status_code, 200)

    def test_application_without_cv_gets_404(self):
        application = JobApplication.objects.create(
            job=self.job_a, applicant=self.applicant, message="Sans CV"
        )
        self.assertEqual(self._cv(application, self.applicant).status_code, 404)


class CvRepresentationTests(PrivateCvBase):
    def test_representation_has_no_cv_url(self):
        self._apply()
        self.client.force_authenticate(self.recruiter_a)
        response = self.client.get("/api/job-applications/")

        self.assertEqual(response.status_code, 200)
        body = json.dumps(response.json())
        self.assertNotIn("cv_file", body)
        self.assertNotIn("/media/", body)
        self.assertNotIn("cvs/", body)
        results = response.json()
        results = (
            results.get("results", results) if isinstance(results, dict) else results
        )
        self.assertTrue(results[0]["has_cv"])

    def test_status_change_response_has_no_cv_url(self):
        application = self._apply()
        self.client.force_authenticate(self.recruiter_a)
        response = self.client.post(f"/api/job-applications/{application.id}/accept/")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("cv_file", response.data)

    def test_cv_is_stored_outside_public_media_root(self):
        application = self._apply()
        name = application.cv_file.name

        self.assertTrue(name.startswith("cvs/"))
        self.assertFalse((Path(settings.MEDIA_ROOT) / name).exists())
        self.assertTrue((Path(settings.PRIVATE_MEDIA_ROOT) / name).exists())


class SignedLocalUrlTests(PrivateCvBase):
    def _signed_url(self, application):
        return self._cv(application, self.applicant).data["url"]

    def test_tampered_token_gets_404(self):
        url = self._signed_url(self._apply())
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url[:-3] + "xyz/").status_code, 404)

    def test_token_cannot_be_forged_for_another_file(self):
        self.client.force_authenticate(None)
        response = self.client.get("/api/private-files/cvs:2026:12:cv.pdf/")
        self.assertEqual(response.status_code, 404)

    def test_expired_token_gets_404(self):
        url = self._signed_url(self._apply())
        self.client.force_authenticate(None)
        later = time.time() + 301
        with patch("django.core.signing.time.time", return_value=later):
            self.assertEqual(self.client.get(url).status_code, 404)


class S3SignedUrlTests(PrivateCvBase):
    """Configuration prod (bucket R2) : l'URL renvoyée est une URL S3 présignée de 5 min."""

    def test_cv_url_is_presigned_for_five_minutes(self):
        application = JobApplication.objects.create(
            job=self.job_a,
            applicant=self.applicant,
            message="x",
            cv_file="cvs/2026/12/cv.pdf",
        )
        with override_settings(STORAGES={**settings.STORAGES, "private": R2_STORAGE}):
            response = self._cv(application, self.recruiter_a)

        self.assertEqual(response.status_code, 200)
        url = urlparse(response.data["url"])
        query = parse_qs(url.query)
        self.assertEqual(url.scheme, "https")
        self.assertIn("r2.cloudflarestorage.com", url.netloc)
        self.assertIn("cvs/2026/12/cv.pdf", url.path)
        self.assertEqual(query["X-Amz-Expires"], ["300"])
        self.assertIn("X-Amz-Signature", query)


class PrivateStorageCheckTests(TestCase):
    def _errors(self):
        from jobs.checks import check_private_storage

        return [error.id for error in check_private_storage()]

    @override_settings(DEBUG=False)
    def test_local_fallback_fails_in_production(self):
        self.assertEqual(self._errors(), ["jobs.E001"])

    @override_settings(DEBUG=True)
    def test_local_fallback_tolerated_in_debug(self):
        self.assertEqual(self._errors(), [])

    def test_bucket_passes_in_production(self):
        with override_settings(
            DEBUG=False, STORAGES={**settings.STORAGES, "private": R2_STORAGE}
        ):
            self.assertEqual(self._errors(), [])


class MigrateCvsCommandTests(TestCase):
    def setUp(self):
        recruiter = _user("+237690000011", is_recruiter=True)
        self.job = JobOffer.objects.create(
            recruiter=recruiter, title="Dev", company_name="A"
        )
        self.public = FileSystemStorage(location=settings.MEDIA_ROOT)
        self.private = get_private_storage()

    def _legacy_application(self, phone, name):
        """Candidature créée avant le correctif : le CV est sur le volume media public."""
        self.public.save(name, ContentFile(PDF))
        return JobApplication.objects.create(
            job=self.job, applicant=_user(phone), message="x", cv_file=name
        )

    def _run(self, *args):
        out = StringIO()
        call_command(
            "migrate_cvs_to_private_storage", *args, stdout=out, stderr=StringIO()
        )
        return out.getvalue()

    def test_copies_then_is_idempotent(self):
        application = self._legacy_application("+237690000012", "cvs/2025/01/a.pdf")

        self.assertIn("copied=1", self._run())
        self.assertEqual(self.private.open("cvs/2025/01/a.pdf").read(), PDF)
        self.assertTrue(self.public.exists("cvs/2025/01/a.pdf"))

        self.assertIn("copied=0, already_private=1", self._run())
        application.refresh_from_db()
        self.assertEqual(application.cv_file.name, "cvs/2025/01/a.pdf")

    def test_dry_run_writes_nothing(self):
        self._legacy_application("+237690000013", "cvs/2025/01/b.pdf")

        self.assertIn("[dry-run] copied=1", self._run("--dry-run", "--delete-source"))
        self.assertFalse(self.private.exists("cvs/2025/01/b.pdf"))
        self.assertTrue(self.public.exists("cvs/2025/01/b.pdf"))

    def test_delete_source_and_purge_orphans(self):
        self._legacy_application("+237690000014", "cvs/2025/01/c.pdf")
        self.public.save("cvs/2024/06/orphan.pdf", ContentFile(PDF))

        output = self._run("--delete-source", "--purge-orphans")

        self.assertIn("deleted=1", output)
        self.assertIn("orphans_deleted=1", output)
        self.assertFalse(self.public.exists("cvs/2025/01/c.pdf"))
        self.assertFalse(self.public.exists("cvs/2024/06/orphan.pdf"))
        self.assertTrue(self.private.exists("cvs/2025/01/c.pdf"))

    def test_keeps_source_when_private_copy_differs(self):
        self._legacy_application("+237690000015", "cvs/2025/01/d.pdf")
        self.private.save("cvs/2025/01/d.pdf", ContentFile(b"%PDF-tronque"))

        with self.assertRaises(CommandError):
            self._run("--delete-source")
        self.assertTrue(self.public.exists("cvs/2025/01/d.pdf"))

    def test_reports_missing_files(self):
        JobApplication.objects.create(
            job=self.job,
            applicant=_user("+237690000016"),
            message="x",
            cv_file="cvs/2025/01/lost.pdf",
        )
        self.assertIn("missing=1", self._run())


class NginxCvLocationTests(TestCase):
    """Filet de sécurité : nginx ne sert jamais /media/cvs/ depuis le volume.

    Le comportement réel (404 sur /media/cvs/, 200 sur le reste de /media/) a été vérifié
    sur un conteneur nginx ; ce test protège la configuration contre une régression.
    """

    def test_prod_and_staging_block_cvs(self):
        for conf in ("nginx.prod.conf", "nginx.staging.conf"):
            with self.subTest(conf=conf):
                text = (REPO_ROOT / "nginx" / conf).read_text()
                block = text.split("location ^~ /media/cvs/ {", 1)
                self.assertEqual(len(block), 2, f"{conf} : bloc /media/cvs/ absent")
                self.assertIn("return 404;", block[1].split("}", 1)[0])
