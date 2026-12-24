"""
Garde-fou transverse (SPEC-04, règle #4) : tout ViewSet qui expose la modification ou la
suppression d'un objet déclare une permission objet, et la refuse à un autre utilisateur.

Un nouveau ViewSet concerné fait échouer `test_every_writable_viewset_is_covered` tant qu'il
n'a pas sa fabrique d'objet dans `FACTORIES`.
"""

from django.urls import get_resolver
from django.urls import URLPattern
from rest_framework.permissions import BasePermission
from rest_framework.test import APIRequestFactory
from rest_framework.test import APITestCase
from rest_framework.viewsets import ViewSetMixin

from companies.models import CompanyProfile
from jobs.models import JobApplication
from jobs.models import JobOffer
from jobs.views import JobApplicationViewSet
from jobs.views import JobOfferViewSet
from marketplace.models import Category
from marketplace.models import Listing
from marketplace.views import ListingViewSet
from users.models import User

WRITE_ACTIONS = {"update", "partial_update", "destroy"}


def _patterns(patterns=None, prefix=""):
    for pattern in patterns or get_resolver().url_patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLPattern):
            yield route, pattern.callback
        else:
            yield from _patterns(pattern.url_patterns, route)


def writable_endpoints():
    """{ViewSet: {méthode HTTP: action}} pour les routes de modification et suppression."""
    found = {}
    for _, callback in _patterns():
        viewset = getattr(callback, "cls", None)
        if viewset is None or not issubclass(viewset, ViewSetMixin):
            continue
        for method, action in callback.actions.items():
            if action in WRITE_ACTIONS:
                found.setdefault(viewset, {})[method] = action
    return found


def _listing(owner):
    category = Category.objects.create(name="Test", slug="test")
    return Listing.objects.create(
        seller=owner, title="t", description="d", price=1000, category=category
    )


def _job_offer(owner):
    return JobOffer.objects.create(
        recruiter=owner, title="t", company_name="c", description="d"
    )


def _job_application(owner):
    recruiter = User.objects.create_user(
        "+237694000009", first_name="R", last_name="R", is_recruiter=True
    )
    return JobApplication.objects.create(
        job=_job_offer(recruiter), applicant=owner, message="m"
    )


# ViewSet -> (préfixe d'URL, fabrique d'un objet appartenant à `owner`).
FACTORIES = {
    ListingViewSet: ("/api/listings/", _listing),
    JobOfferViewSet: ("/api/job-offers/", _job_offer),
    JobApplicationViewSet: ("/api/job-applications/", _job_application),
}


class ViewSetPermissionTests(APITestCase):
    def setUp(self):
        self.owner = self.make_user("+237694000001")
        # L'intrus a tous les rôles : seule la propriété de l'objet peut l'arrêter.
        self.intruder = self.make_user("+237694000002")
        CompanyProfile.objects.create(
            owner=self.intruder, name="Intrus", is_verified=True
        )

    def make_user(self, phone):
        return User.objects.create_user(
            phone,
            first_name="A",
            last_name="B",
            is_seller=True,
            is_recruiter=True,
            is_courier=True,
        )

    def test_every_writable_viewset_is_covered(self):
        self.assertEqual(
            {viewset.__name__ for viewset in writable_endpoints()},
            {viewset.__name__ for viewset in FACTORIES},
        )

    def test_write_actions_declare_an_object_permission(self):
        for viewset, methods in writable_endpoints().items():
            for method, action in methods.items():
                with self.subTest(viewset=viewset.__name__, action=action):
                    view = viewset(
                        action=action,
                        request=getattr(APIRequestFactory(), method)("/"),
                    )
                    self.assertTrue(
                        any(
                            type(permission).has_object_permission
                            is not BasePermission.has_object_permission
                            for permission in view.get_permissions()
                        ),
                        "aucune permission objet déclarée",
                    )

    def test_write_actions_refuse_another_user(self):
        endpoints = writable_endpoints()
        self.client.force_authenticate(self.intruder)
        for viewset, (prefix, factory) in FACTORIES.items():
            obj = factory(self.owner)
            for method in endpoints.get(viewset, {}):
                with self.subTest(viewset=viewset.__name__, method=method):
                    response = getattr(self.client, method)(f"{prefix}{obj.pk}/", {})
                    self.assertIn(response.status_code, (403, 404))
                    self.assertTrue(type(obj).objects.filter(pk=obj.pk).exists())
