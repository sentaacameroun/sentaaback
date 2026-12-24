import os

from django.conf import settings
from django.core import signing
from django.core.exceptions import SuspiciousFileOperation
from django.db import IntegrityError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from drf_spectacular.utils import OpenApiParameter
from rest_framework import filters
from rest_framework import mixins
from rest_framework import permissions
from rest_framework import serializers
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from jobs.models import JobApplication
from jobs.models import JobOffer
from jobs.models import JobOfferFavorite
from jobs.permissions import IsApplicant
from jobs.permissions import IsApplicantOrApplicationRecruiter
from jobs.permissions import IsApplicationRecruiter
from jobs.permissions import IsOwnerRecruiter
from jobs.permissions import IsVerifiedRecruiter
from jobs.serializers import ALREADY_APPLIED
from jobs.serializers import JobApplicationSerializer
from jobs.serializers import JobOfferSerializer
from jobs.storage import get_private_storage
from jobs.storage import unsign_private_file_name
from notifications.tasks import send_push_notification_task


class JobOfferViewSet(viewsets.ModelViewSet):
    serializer_class = JobOfferSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_fields = ["recruiter"]
    search_fields = ["title", "company_name", "description"]

    def get_queryset(self):
        # Le public ne voit que les offres actives. Leur auteur retrouve aussi celles qu'il
        # a désactivées : une par une, ou en liste (Espace Entreprise > Mes offres,
        # `?recruiter=<son_id>`).
        visible = JobOffer.PUBLISHED
        user = self.request.user
        own_list = self.request.query_params.get("recruiter") == str(user.pk)
        if user.is_authenticated and (self.action != "list" or own_list):
            visible |= Q(recruiter=user)
        return JobOffer.objects.filter(visible)

    def get_permissions(self):
        if self.action in ("toggle_favorite", "favorites"):
            return [permissions.IsAuthenticated()]
        if self.action == "create":
            return [IsVerifiedRecruiter()]
        if self.action == "activate":
            # Réactiver, c'est publier : mêmes conditions que la création.
            return [IsVerifiedRecruiter(), IsOwnerRecruiter()]
        if self.action in ("update", "partial_update", "destroy", "deactivate"):
            return [IsOwnerRecruiter()]
        return [permissions.AllowAny()]

    def _own_company(self):
        """Rattachement imposé à chaque écriture (SPEC-04, R-32)."""
        company = getattr(self.request.user, "company_profile", None)
        if company is None:
            return {"company": None}
        return {"company": company, "company_name": company.name}

    def perform_create(self, serializer):
        serializer.save(recruiter=self.request.user, **self._own_company())

    def perform_update(self, serializer):
        serializer.save(**self._own_company())

    def _set_active(self, is_active):
        job = self.get_object()
        job.is_active = is_active
        job.save(update_fields=["is_active"])
        return Response(self.get_serializer(job).data)

    @extend_schema(summary="Remettre une offre en ligne", request=None)
    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        return self._set_active(True)

    @extend_schema(summary="Retirer une offre sans la supprimer", request=None)
    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        return self._set_active(False)

    @action(detail=True, methods=["post"])
    def toggle_favorite(self, request, pk=None):
        job = self.get_object()
        favorite, created = JobOfferFavorite.objects.get_or_create(
            user=request.user, job=job
        )
        if not created:
            favorite.delete()
            return Response({"favorited": False})
        return Response({"favorited": True})

    @action(detail=False)
    def favorites(self, request):
        queryset = JobOffer.objects.filter(
            favorited_by__user=request.user, recruiter__is_active=True
        ).distinct()
        page = self.paginate_queryset(queryset)
        serializer = self.get_serializer(
            page if page is not None else queryset, many=True
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)


class JobApplicationViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    # Pas de modification (SPEC-04, R-30 et R-31) : une candidature envoyée ne change plus,
    # ni de contenu ni d'offre. Pour corriger, le candidat la retire et postule à nouveau.
    serializer_class = JobApplicationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # Le CV est contrôlé par la permission objet (candidat ou recruteur de l'offre) :
        # un tiers authentifié reçoit 403, pas 404 (critère de SPEC-06).
        if self.action == "cv":
            return JobApplication.objects.select_related("job")
        user = self.request.user
        received, sent = Q(job__recruiter=user), Q(applicant=user)
        applications = JobApplication.objects.select_related("job", "applicant")
        if self.action != "list":
            return applications.filter(received | sent)
        # Un recruteur peut aussi postuler (R-34). Sans `role`, chacun garde sa liste
        # habituelle : candidatures reçues pour un recruteur, envoyées pour les autres.
        default = "recruiter" if user.is_recruiter else "applicant"
        role = self.request.query_params.get("role", default)
        if role not in ("recruiter", "applicant"):
            raise serializers.ValidationError(
                {"role": ["Valeurs possibles : recruiter, applicant."]}
            )
        return applications.filter(received if role == "recruiter" else sent)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "role",
                enum=["recruiter", "applicant"],
                description="`recruiter` : candidatures reçues. `applicant` : envoyées.",
            )
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_permissions(self):
        if self.action in ("accept", "reject", "mark_reviewed"):
            return [permissions.IsAuthenticated(), IsApplicationRecruiter()]
        if self.action == "cv":
            return [permissions.IsAuthenticated(), IsApplicantOrApplicationRecruiter()]
        if self.action == "destroy":
            return [permissions.IsAuthenticated(), IsApplicant()]
        return super().get_permissions()

    def perform_create(self, serializer):
        try:
            with transaction.atomic():
                application = serializer.save(applicant=self.request.user)
        except IntegrityError:
            # Double envoi simultané : les deux requêtes ont passé `validate_job`.
            raise serializers.ValidationError({"job": [ALREADY_APPLIED]}) from None
        transaction.on_commit(
            lambda: send_push_notification_task.delay(
                user_id=application.job.recruiter_id,
                title="Nouvelle candidature",
                body=f"Nouvelle candidature pour {application.job.title}",
                data={"type": "job_application", "id": str(application.id)},
            )
        )

    # `JobApplicationSerializer.status` est en lecture seule pour tout le monde (y compris
    # le recruteur) — jusqu'ici aucun endpoint ne permettait à un recruteur de répondre à une
    # candidature reçue. Même pattern que `marketplace.OfferViewSet` (accept/reject).
    def _respond(self, request, pk, new_status):
        application = self.get_object()
        application.status = new_status
        application.save(update_fields=["status"])
        transaction.on_commit(
            lambda: send_push_notification_task.delay(
                user_id=application.applicant_id,
                title="Candidature mise à jour",
                body="Ta candidature a été mise à jour",
                data={"type": "job_application", "id": str(application.id)},
            )
        )
        return Response(JobApplicationSerializer(application).data)

    @action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        return self._respond(request, pk, "accepted")

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._respond(request, pk, "rejected")

    @action(detail=True, methods=["post"], url_path="mark_reviewed")
    def mark_reviewed(self, request, pk=None):
        return self._respond(request, pk, "reviewed")

    @action(detail=True, methods=["get"])
    def cv(self, request, pk=None):
        """URL de téléchargement du CV, signée et valable PRIVATE_FILE_URL_TTL_SECONDS.

        Renvoie du JSON plutôt qu'une redirection : le client ne doit pas renvoyer son en-tête
        `Authorization` au bucket (S3 refuse une requête signée deux fois).
        """
        application = self.get_object()
        if not application.cv_file:
            raise Http404("Aucun CV joint à cette candidature.")
        response = Response(
            {
                "url": request.build_absolute_uri(application.cv_file.url),
                "expires_in": settings.PRIVATE_FILE_URL_TTL_SECONDS,
            }
        )
        response["Cache-Control"] = "private, no-store"
        return response


def private_file(request, token):
    """Sert un fichier du stockage privé local (dev, tests) sur présentation d'un jeton signé.

    Le jeton, émis par `PrivateFileSystemStorage.url()` après le contrôle d'accès de l'action
    `cv`, porte le nom du fichier et expire comme une URL signée S3. Jeton invalide, expiré
    ou fichier absent : 404, sans distinguer les cas.
    """
    try:
        name = unsign_private_file_name(token)
    except signing.BadSignature:
        raise Http404
    try:
        handle = get_private_storage().open(name, "rb")
    except (FileNotFoundError, SuspiciousFileOperation):
        raise Http404
    response = FileResponse(handle, as_attachment=True, filename=os.path.basename(name))
    response["Cache-Control"] = "private, no-store"
    return response
