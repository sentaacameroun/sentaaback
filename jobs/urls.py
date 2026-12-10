from django.urls import include
from django.urls import path
from rest_framework.routers import DefaultRouter

from jobs.views import JobApplicationViewSet
from jobs.views import JobOfferViewSet
from jobs.views import private_file

router = DefaultRouter()
router.register(r"job-offers", JobOfferViewSet, basename="job-offer")
router.register(r"job-applications", JobApplicationViewSet, basename="job-application")
urlpatterns = [
    path("", include(router.urls)),
    # Repli local du stockage privé (dev, tests) : jeton signé à durée courte, voir
    # jobs/storage.py. En staging/prod, les CV sont servis par le bucket (URL signée S3).
    path("private-files/<str:token>/", private_file, name="job-private-file"),
]
