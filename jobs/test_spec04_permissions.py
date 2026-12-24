"""SPEC-04 lot 2 — candidatures et offres d'emploi (R-30 à R-34)."""

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APITestCase

from companies.models import CompanyProfile
from jobs.models import JobApplication
from jobs.models import JobOffer
from users.models import User


def _user(phone, **extra):
    return User.objects.create_user(
        phone_number=phone, first_name="Prénom", last_name="Nom", **extra
    )


class JobsPermissionBase(APITestCase):
    def setUp(self):
        self.recruiter = _user("+237691000001", is_recruiter=True)
        self.company = CompanyProfile.objects.create(
            owner=self.recruiter, name="Ma Boîte", is_verified=True
        )
        self.other_recruiter = _user("+237691000002", is_recruiter=True)
        self.other_company = CompanyProfile.objects.create(
            owner=self.other_recruiter, name="Banque Connue", is_verified=True
        )
        self.talent = _user("+237691000003")
        self.job = self.make_job(self.recruiter, self.company)
        self.other_job = self.make_job(self.other_recruiter, self.other_company)

    def make_job(self, recruiter, company, **fields):
        return JobOffer.objects.create(
            recruiter=recruiter,
            company=company,
            title="Dev",
            company_name=company.name,
            description="d",
            **fields,
        )

    def apply(self, applicant, job):
        return JobApplication.objects.create(job=job, applicant=applicant, message="m")

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client


class ReceivedApplicationTests(JobsPermissionBase):
    """R-30, R-31 : personne ne réécrit une candidature, seul le candidat la retire."""

    def setUp(self):
        super().setUp()
        self.application = self.apply(self.talent, self.job)
        self.url = f"/api/job-applications/{self.application.id}/"

    def test_recruiter_cannot_rewrite_a_received_application(self):
        response = self.as_user(self.recruiter).patch(self.url, {"message": "réécrit"})

        self.assertEqual(response.status_code, 405)
        self.application.refresh_from_db()
        self.assertEqual(self.application.message, "m")

    def test_recruiter_cannot_delete_a_received_application(self):
        response = self.as_user(self.recruiter).delete(self.url)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(JobApplication.objects.filter(pk=self.application.pk).exists())

    def test_applicant_cannot_move_an_application_to_another_offer(self):
        client = self.as_user(self.talent)
        for method in (client.patch, client.put):
            response = method(self.url, {"job": self.other_job.id, "message": "m"})
            self.assertEqual(response.status_code, 405)

        self.application.refresh_from_db()
        self.assertEqual(self.application.job, self.job)

    def test_applicant_withdraws_their_application(self):
        response = self.as_user(self.talent).delete(self.url)

        self.assertEqual(response.status_code, 204)
        self.assertFalse(JobApplication.objects.filter(pk=self.application.pk).exists())

    def test_applying_twice_is_a_clean_error(self):
        response = self.as_user(self.talent).post(
            "/api/job-applications/", {"job": self.job.id, "message": "encore"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("job", response.data)


class OfferCompanyTests(JobsPermissionBase):
    """R-32 : l'offre porte toujours l'entreprise de son auteur."""

    payload = {
        "title": "Comptable",
        "description": "d",
        "company_name": "Banque Connue",
    }

    def test_company_in_the_request_is_ignored_on_creation(self):
        response = self.as_user(self.recruiter).post(
            "/api/job-offers/", {**self.payload, "company": self.other_company.id}
        )

        self.assertEqual(response.status_code, 201, response.data)
        job = JobOffer.objects.get(pk=response.data["id"])
        self.assertEqual(job.company, self.company)
        # Le texte libre aussi : la recherche et l'admin l'utilisent.
        self.assertEqual(job.company_name, "Ma Boîte")
        self.assertEqual(response.data["company_name"], "Ma Boîte")

    def test_company_in_the_request_is_ignored_on_update(self):
        response = self.as_user(self.recruiter).patch(
            f"/api/job-offers/{self.job.id}/",
            {"title": "Nouveau", "company": self.other_company.id},
        )

        self.assertEqual(response.status_code, 200)
        self.job.refresh_from_db()
        self.assertEqual((self.job.title, self.job.company), ("Nouveau", self.company))

    def test_recruiter_cannot_be_chosen_by_the_client(self):
        response = self.as_user(self.recruiter).post(
            "/api/job-offers/", {**self.payload, "recruiter": self.other_recruiter.id}
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            JobOffer.objects.get(pk=response.data["id"]).recruiter, self.recruiter
        )


class OfferActivationTests(JobsPermissionBase):
    """R-33 : le recruteur désactive et réactive son offre."""

    def url(self, action, job=None):
        return f"/api/job-offers/{(job or self.job).id}/{action}/"

    def test_owner_deactivates_then_reactivates(self):
        client = self.as_user(self.recruiter)

        response = client.post(self.url("deactivate"))
        self.assertEqual(
            (response.status_code, response.data["is_active"]), (200, False)
        )
        listed = [job["id"] for job in client.get("/api/job-offers/").data["results"]]
        self.assertNotIn(str(self.job.id), listed)
        # Une offre désactivée reste consultable et modifiable par son auteur.
        detail = f"/api/job-offers/{self.job.id}/"
        self.assertEqual(client.get(detail).status_code, 200)
        self.assertEqual(client.patch(detail, {"title": "V2"}).status_code, 200)

        response = client.post(self.url("activate"))
        self.assertEqual(
            (response.status_code, response.data["is_active"]), (200, True)
        )

    def test_inactive_offer_stays_hidden_from_others(self):
        self.as_user(self.recruiter).post(self.url("deactivate"))

        response = self.as_user(self.talent).get(f"/api/job-offers/{self.job.id}/")
        self.assertEqual(response.status_code, 404)

    def test_other_recruiter_cannot_toggle_the_offer(self):
        client = self.as_user(self.other_recruiter)
        self.assertEqual(client.post(self.url("deactivate")).status_code, 403)
        self.job.refresh_from_db()
        self.assertTrue(self.job.is_active)

    def test_unverified_company_cannot_republish(self):
        # Réactiver, c'est publier : mêmes conditions que la création.
        CompanyProfile.objects.filter(pk=self.company.pk).update(is_verified=False)
        JobOffer.objects.filter(pk=self.job.pk).update(is_active=False)
        recruiter = User.objects.get(pk=self.recruiter.pk)

        response = self.as_user(recruiter).post(self.url("activate"))

        self.assertEqual(response.status_code, 403)
        self.job.refresh_from_db()
        self.assertFalse(self.job.is_active)

    def test_is_active_is_still_not_writable_by_update(self):
        self.as_user(self.recruiter).patch(
            f"/api/job-offers/{self.job.id}/", {"is_active": False}
        )
        self.job.refresh_from_db()
        self.assertTrue(self.job.is_active)


class DualRoleTests(JobsPermissionBase):
    """R-34 : un recruteur postule aussi, et sépare candidatures reçues et envoyées."""

    def setUp(self):
        super().setUp()
        self.received = self.apply(self.talent, self.job)
        self.sent = self.apply(self.recruiter, self.other_job)

    def ids(self, query=""):
        response = self.client.get(f"/api/job-applications/{query}")
        self.assertEqual(response.status_code, 200)
        return [item["id"] for item in response.data["results"]]

    def test_role_filter_separates_received_and_sent(self):
        self.as_user(self.recruiter)
        self.assertEqual(self.ids("?role=recruiter"), [str(self.received.id)])
        self.assertEqual(self.ids("?role=applicant"), [str(self.sent.id)])

    def test_default_list_is_unchanged(self):
        self.as_user(self.recruiter)
        self.assertEqual(self.ids(), [str(self.received.id)])
        self.as_user(self.talent)
        self.assertEqual(self.ids(), [str(self.received.id)])

    def test_role_filter_never_widens_access(self):
        self.as_user(self.talent)
        self.assertEqual(self.ids("?role=recruiter"), [])

    def test_unknown_role_is_rejected(self):
        response = self.as_user(self.recruiter).get("/api/job-applications/?role=admin")
        self.assertEqual(response.status_code, 400)

    def test_recruiter_reads_and_withdraws_their_own_application(self):
        client = self.as_user(self.recruiter)
        url = f"/api/job-applications/{self.sent.id}/"
        self.assertEqual(client.get(url).status_code, 200)
        # Partie prenante, mais pas recruteur de cette offre.
        self.assertEqual(client.post(f"{url}accept/").status_code, 403)
        self.assertEqual(client.delete(url).status_code, 204)

    def test_recruiter_cannot_apply_to_their_own_offer(self):
        cv = SimpleUploadedFile("cv.pdf", b"%PDF-1.4", content_type="application/pdf")
        response = self.as_user(self.recruiter).post(
            "/api/job-applications/",
            {"job": self.job.id, "message": "moi", "cv_file": cv},
        )
        self.assertEqual(response.status_code, 400)
