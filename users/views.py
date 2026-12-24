import logging

from cloudinary.exceptions import Error as CloudinaryError
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from drf_spectacular.utils import inline_serializer
from drf_spectacular.utils import OpenApiResponse
from rest_framework import mixins
from rest_framework import permissions
from rest_framework import serializers
from rest_framework import status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

from common.images.validators import ImageFileValidator
from users.models import PayoutAccount
from users.permissions import IsPayoutAccountOwner
from users.serializers import EmailChangeConfirmSerializer
from users.serializers import EmailChangeSerializer
from users.serializers import OTPRequestSerializer
from users.serializers import OTPVerifySerializer
from users.serializers import PayoutAccountSerializer
from users.serializers import PayoutAccountVerifySerializer
from users.serializers import PhoneChangeConfirmSerializer
from users.serializers import PhoneChangeSerializer
from users.serializers import RegisterSerializer
from users.serializers import UserSerializer
from users.services.accounts import change_email
from users.services.accounts import change_phone
from users.services.accounts import log_in
from users.services.accounts import send_email_change_code
from users.services.accounts import send_login_code
from users.services.accounts import send_phone_change_code
from users.services.deletion import DeletionRefused
from users.services.deletion import request_deletion
from users.services.otpservice import OTPSendError
from users.services.payoutaccounts import AccountNotVerified
from users.services.payoutaccounts import MissingEmail
from users.services.payoutaccounts import activate_account
from users.services.payoutaccounts import send_verification_code
from users.services.payoutaccounts import verify_account

User = get_user_model()
logger = logging.getLogger(__name__)

# Même plafond de poids que le champ modèle User.courier_id_document (voir users/models.py) :
# revalidé ici car cette vue assigne/sauvegarde directement le champ sans passer par un
# serializer/ModelForm, donc sans jamais déclencher `Model.full_clean()` (le seul moment où
# le validateur posé sur le champ modèle s'exécuterait autrement).
_validate_courier_document = ImageFileValidator(max_bytes=5 * 1024 * 1024)


class CodeView(APIView):
    """Vue qui envoie ou vérifie un code par email : plafond large par adresse IP, les
    limites fines étant par destinataire (users/services/otpservice.py)."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"


_LIMITED = OpenApiResponse(
    description="Trop d'envois ou d'essais : attendre `Retry-After` secondes"
)
_SEND_FAILED = OpenApiResponse(description="L'email n'a pas pu être envoyé")


def _missing_email():
    return Response(
        {"error": "Ajoute d'abord un email à ton compte : il reçoit le code."},
        status=400,
    )


class RegisterView(CodeView):
    @extend_schema(
        summary="Inscription (compte inactif jusqu'à la vérification de l'email)",
        request=RegisterSerializer,
        responses={
            201: UserSerializer,
            400: OpenApiResponse(description="Erreur de validation"),
            429: _LIMITED,
            502: _SEND_FAILED,
        },
        tags=["Authentification"],
    )
    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        try:
            send_login_code(user.email)
        except OTPSendError:
            return Response(
                {"error": "Compte créé mais l'envoi du code OTP a échoué, réessayez."},
                status=502,
            )
        return Response(
            {
                "message": "Utilisateur créé. Code OTP envoyé.",
                "user": UserSerializer(user).data,
            },
            status=status.HTTP_201_CREATED,
        )


class LoginOTPRequestView(CodeView):
    @extend_schema(
        summary="Demander un code de connexion par email",
        request=OTPRequestSerializer,
        responses={
            200: OpenApiResponse(description="Code envoyé si un compte correspond"),
            429: _LIMITED,
            502: _SEND_FAILED,
        },
        tags=["Authentification"],
    )
    def post(self, request):
        serializer = OTPRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Réponse identique que le compte existe ou non (audit MINEUR #15).
        try:
            send_login_code(serializer.validated_data["email"])
        except OTPSendError:
            return Response(
                {"error": "Échec de l'envoi du code OTP, réessayez."}, status=502
            )
        return Response(
            {"message": "Si un compte correspond, un code OTP a été envoyé."}
        )


class LoginOTPVerifyView(CodeView):
    @extend_schema(
        summary="Se connecter avec le code reçu (active le compte la première fois)",
        request=OTPVerifySerializer,
        responses={
            200: UserSerializer,
            400: OpenApiResponse(description="Code invalide ou expiré"),
            429: _LIMITED,
        },
        tags=["Authentification"],
    )
    def post(self, request):
        serializer = OTPVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user, deletion_cancelled = log_in(
            serializer.validated_data["email"], serializer.validated_data["otp_code"]
        )
        if user is None:
            return Response({"error": "Code invalide ou expiré."}, status=400)
        refresh = RefreshToken.for_user(user)
        return Response(
            {
                "refresh": str(refresh),
                "access": str(refresh.access_token),
                "user": UserSerializer(user).data,
                "deletion_cancelled": deletion_cancelled,
            }
        )


class LogoutView(APIView):
    """Révoque un refresh token en le blacklistant (nécessite l'app
    token_blacklist + BLACKLIST_AFTER_ROTATION, voir settings.SIMPLE_JWT).
    Une fois blacklisté, le token est refusé par TokenRefreshView."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Déconnexion (révocation du refresh token)",
        responses={
            205: OpenApiResponse(description="Token révoqué"),
            400: OpenApiResponse(description="Refresh token manquant ou invalide"),
        },
        tags=["Authentification"],
    )
    def post(self, request):
        refresh_token = request.data.get("refresh")
        if not refresh_token:
            return Response(
                {"error": "Le refresh token est requis."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            RefreshToken(refresh_token).blacklist()
        except TokenError:
            return Response(
                {"error": "Token invalide ou déjà révoqué."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(status=status.HTTP_205_RESET_CONTENT)


class MeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(UserSerializer(request.user).data)

    def patch(self, request):
        serializer = UserSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        if "latitude" in request.data or "longitude" in request.data:
            user.location_updated_at = timezone.now()
            user.save(update_fields=["location_updated_at"])
        return Response(UserSerializer(user).data)


class EmailChangeView(CodeView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Changer d'email : envoyer un code à la nouvelle adresse",
        request=EmailChangeSerializer,
        responses={
            200: OpenApiResponse(description="Code envoyé"),
            400: OpenApiResponse(description="Adresse invalide ou déjà utilisée"),
            429: _LIMITED,
            502: _SEND_FAILED,
        },
        tags=["Compte"],
    )
    def post(self, request):
        serializer = EmailChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            send_email_change_code(request.user, serializer.validated_data["email"])
        except OTPSendError:
            return Response(
                {"error": "Échec de l'envoi du code, réessayez."}, status=502
            )
        return Response({"message": "Code envoyé à la nouvelle adresse."})


class EmailChangeConfirmView(CodeView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Changer d'email : confirmer avec le code reçu",
        request=EmailChangeConfirmSerializer,
        responses={
            200: UserSerializer,
            400: OpenApiResponse(description="Code invalide ou adresse déjà utilisée"),
            429: _LIMITED,
        },
        tags=["Compte"],
    )
    def post(self, request):
        serializer = EmailChangeConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            changed = change_email(request.user, data["email"], data["otp_code"])
        except IntegrityError:  # adresse prise entre la validation et l'écriture
            return Response({"email": ["Cet email est déjà utilisé."]}, status=400)
        if not changed:
            return Response({"error": "Code invalide ou expiré."}, status=400)
        return Response(UserSerializer(request.user).data)


class PhoneChangeView(CodeView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Changer de numéro : envoyer un code à l'email du membre",
        request=PhoneChangeSerializer,
        responses={
            200: OpenApiResponse(description="Code envoyé"),
            400: OpenApiResponse(description="Numéro invalide ou déjà utilisé"),
            429: _LIMITED,
            502: _SEND_FAILED,
        },
        tags=["Compte"],
    )
    def post(self, request):
        serializer = PhoneChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not request.user.email:
            return _missing_email()
        try:
            send_phone_change_code(
                request.user, serializer.validated_data["phone_number"]
            )
        except OTPSendError:
            return Response(
                {"error": "Échec de l'envoi du code, réessayez."}, status=502
            )
        return Response({"message": "Code envoyé à ton adresse email."})


class PhoneChangeConfirmView(CodeView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Changer de numéro : confirmer avec le code reçu",
        request=PhoneChangeConfirmSerializer,
        responses={
            200: UserSerializer,
            400: OpenApiResponse(description="Code invalide ou numéro déjà utilisé"),
            429: _LIMITED,
        },
        tags=["Compte"],
    )
    def post(self, request):
        serializer = PhoneChangeConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not request.user.email:
            return _missing_email()
        data = serializer.validated_data
        try:
            changed = change_phone(request.user, data["phone_number"], data["otp_code"])
        except IntegrityError:  # numéro pris entre la validation et l'écriture
            return Response(
                {"phone_number": ["Ce numéro est déjà utilisé."]}, status=400
            )
        if not changed:
            return Response({"error": "Code invalide ou expiré."}, status=400)
        return Response(UserSerializer(request.user).data)


class AccountDeletionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Supprimer son compte (annulable en se reconnectant)",
        description="Désactive le compte et ferme toutes ses sessions immédiatement.",
        request=None,
        responses={
            200: inline_serializer(
                "AccountDeletion",
                {
                    "message": serializers.CharField(),
                    "deletion_date": serializers.DateTimeField(),
                },
            ),
            409: inline_serializer(
                "AccountDeletionRefused",
                {
                    "error": serializers.CharField(),
                    "orders": serializers.IntegerField(),
                    "deliveries": serializers.IntegerField(),
                    "payouts": serializers.IntegerField(),
                },
            ),
        },
        tags=["Compte"],
    )
    def post(self, request):
        try:
            deletion_date = request_deletion(request.user)
        except DeletionRefused as exc:
            return Response(
                {
                    "error": "Termine d'abord tes commandes, livraisons et paiements "
                    "en cours.",
                    **exc.commitments,
                },
                status=409,
            )
        return Response(
            {
                "message": "Compte désactivé. Reconnecte-toi avant la date de "
                "suppression pour annuler.",
                "deletion_date": deletion_date,
            }
        )


class ApplyCourierView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        if user.is_courier:
            return Response({"detail": "Vous êtes déjà coursier."}, status=200)
        if user.courier_application_status == "pending":
            return Response(
                {"detail": "Candidature déjà en attente de validation."}, status=200
            )

        vehicle_type = request.data.get("vehicle_type")
        if vehicle_type not in dict(User.COURIER_VEHICLE_CHOICES):
            return Response(
                {"error": "Type de véhicule invalide (moto, velo ou voiture)."},
                status=400,
            )
        id_document = request.data.get("id_document")
        if not id_document:
            return Response(
                {"error": "Une photo de pièce d'identité est requise."}, status=400
            )
        try:
            _validate_courier_document(id_document)
        except DjangoValidationError as exc:
            return Response({"error": " ".join(exc.messages)}, status=400)

        user.courier_vehicle_type = vehicle_type
        user.courier_id_document = id_document
        user.courier_application_status = "pending"
        try:
            with transaction.atomic():
                user.save(
                    update_fields=[
                        "courier_vehicle_type",
                        "courier_id_document",
                        "courier_application_status",
                    ]
                )
        except CloudinaryError:
            logger.exception(
                "Échec upload Cloudinary pour la pièce d'identité de l'utilisateur %s",
                user.id,
            )
            return Response(
                {
                    "error": (
                        "Service de stockage d'images momentanément indisponible, réessayez."
                    )
                },
                status=502,
            )
        return Response(
            {"detail": "Candidature envoyée, en attente de validation."}, status=201
        )


@extend_schema(tags=["Comptes de paiement"])
class PayoutAccountViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """
    Comptes Mobile Money sur lesquels l'utilisateur est payé. Ni modification ni suppression :
    changer de numéro, c'est ajouter un compte et le vérifier, l'historique des paiements
    garde sa destination réelle.
    """

    serializer_class = PayoutAccountSerializer
    permission_classes = [permissions.IsAuthenticated, IsPayoutAccountOwner]
    pagination_class = None

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PayoutAccount.objects.none()
        return PayoutAccount.objects.filter(user=self.request.user)

    def get_throttles(self):
        # Chaque demande envoie un message (payant par SMS) : quota serré.
        scope = {
            "create": "payout_account_code",
            "request_otp": "payout_account_code",
            "verify": "otp",
        }.get(self.action)
        if scope is None:
            return super().get_throttles()
        self.throttle_scope = scope
        return [ScopedRateThrottle()]

    def _send_code(self, account, success_status):
        try:
            send_verification_code(account)
        except MissingEmail:
            return _missing_email()
        except OTPSendError:
            return Response(
                {"error": "Échec de l'envoi du code, réessayez."}, status=502
            )
        return Response(self.get_serializer(account).data, status=success_status)

    @extend_schema(summary="Ajouter un compte (envoie un code pour le confirmer)")
    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        account, created = PayoutAccount.objects.get_or_create(
            user=request.user,
            operator=serializer.validated_data["operator"],
            msisdn=serializer.validated_data["msisdn"],
        )
        if account.verified_at:
            return Response(self.get_serializer(account).data)
        return self._send_code(account, 201 if created else 200)

    @extend_schema(summary="Renvoyer le code de vérification", request=None)
    @action(detail=True, methods=["post"], url_path="request-otp")
    def request_otp(self, request, pk=None):
        account = self.get_object()
        if account.verified_at:
            return Response({"error": "Ce compte est déjà vérifié."}, status=400)
        return self._send_code(account, 200)

    @extend_schema(
        summary="Vérifier le compte et l'activer",
        request=PayoutAccountVerifySerializer,
        responses=PayoutAccountSerializer,
    )
    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        account = self.get_object()
        serializer = PayoutAccountVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            verified = verify_account(account, serializer.validated_data["otp_code"])
        except MissingEmail:
            return _missing_email()
        if not verified:
            return Response({"error": "Code invalide ou expiré."}, status=400)
        return Response(self.get_serializer(account).data)

    @extend_schema(summary="Choisir ce compte (déjà vérifié)", request=None)
    @action(detail=True, methods=["post"], url_path="set-default")
    def set_default(self, request, pk=None):
        account = self.get_object()
        try:
            activate_account(account)
        except AccountNotVerified:
            return Response(
                {"error": "Ce compte doit d'abord être vérifié."}, status=400
            )
        return Response(self.get_serializer(account).data)
