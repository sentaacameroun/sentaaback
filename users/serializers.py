from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from common.images.fields import CloudinaryImageField
from users.models import PayoutAccount
from users.services.accounts import register_account

User = get_user_model()


class NormalizedEmailField(serializers.EmailField):
    """Email en minuscules : il identifie le compte et ses codes."""

    default_error_messages = {
        "required": "L'email est obligatoire : c'est lui qui reçoit le code."
    }

    def __init__(self, **kwargs):
        super().__init__(max_length=254, **kwargs)

    def to_internal_value(self, data):
        return super().to_internal_value(data).lower()


# Une inscription non vérifiée ne réserve ni son email ni son numéro.
_established_accounts = User.objects.exclude(is_active=False, registration_pending=True)


def _accepted_country(value):
    if value.country_code not in settings.REGISTRATION_COUNTRY_CODES:
        accepted = ", ".join(f"+{c}" for c in settings.REGISTRATION_COUNTRY_CODES)
        raise serializers.ValidationError(f"Indicatifs acceptés : {accepted}.")


def _new_phone_validators():
    return [
        _accepted_country,
        UniqueValidator(
            queryset=_established_accounts, message="Ce numéro est déjà utilisé."
        ),
    ]


def _unused_email():
    return UniqueValidator(
        queryset=_established_accounts, message="Cet email est déjà utilisé."
    )


class UserSerializer(serializers.ModelSerializer):
    courier_id_document = CloudinaryImageField(
        read_only=True, variant="full", signed=True
    )

    class Meta:
        model = User

        fields = [
            "id",
            "phone_number",
            "first_name",
            "last_name",
            "email",
            "newsletter_opt_in",
            "is_seller",
            "is_recruiter",
            "is_courier",
            "courier_application_status",
            "courier_vehicle_type",
            "courier_id_document",
            "is_available",
            "latitude",
            "longitude",
            "location_updated_at",
        ]

        read_only_fields = [
            "id",
            # Changés par /me/phone/change/ et /me/email/change/, après vérification.
            "phone_number",
            "email",
            "is_seller",
            "is_recruiter",
            "is_courier",
            "courier_application_status",
            "courier_vehicle_type",
            "location_updated_at",
        ]

    def validate_is_available(self, value):
        # Seul un coursier peut se déclarer disponible (audit MINEUR #16).
        # `is_courier` étant read-only, on se fie à l'état persisté de l'instance.
        if value and not (self.instance and self.instance.is_courier):
            raise serializers.ValidationError(
                "Seuls les coursiers peuvent se déclarer disponibles."
            )
        return value


class RegisterSerializer(serializers.ModelSerializer):
    phone_number = PhoneNumberField(validators=_new_phone_validators())
    email = NormalizedEmailField(validators=[_unused_email()])

    class Meta:
        model = User
        fields = ["phone_number", "first_name", "last_name", "email", "password"]
        extra_kwargs = {"password": {"write_only": True}}

    def create(self, validated_data):
        try:
            return register_account(**validated_data)
        except IntegrityError:  # deux inscriptions simultanées
            raise serializers.ValidationError(
                {"email": ["Cet email ou ce numéro vient d'être utilisé."]}
            ) from None


class OTPRequestSerializer(serializers.Serializer):
    # Email seul : le numéro est déclaré, jamais vérifié tant que l'envoi de SMS n'est pas
    # activé. Un code par SMS ouvrirait le compte au vrai titulaire du numéro.
    email = NormalizedEmailField()


class OTPVerifySerializer(OTPRequestSerializer):
    otp_code = serializers.CharField(max_length=6, min_length=6)


class EmailChangeSerializer(serializers.Serializer):
    email = NormalizedEmailField(validators=[_unused_email()])


class EmailChangeConfirmSerializer(EmailChangeSerializer):
    otp_code = serializers.CharField(max_length=6, min_length=6)


class PhoneChangeSerializer(serializers.Serializer):
    phone_number = PhoneNumberField(validators=_new_phone_validators())


class PhoneChangeConfirmSerializer(PhoneChangeSerializer):
    otp_code = serializers.CharField(max_length=6, min_length=6)


class PayoutAccountSerializer(serializers.ModelSerializer):
    msisdn = PhoneNumberField()
    # Double saisie : sans SMS, rien d'autre ne détecte un numéro mal tapé, et l'argent
    # partirait chez quelqu'un d'autre.
    msisdn_confirm = PhoneNumberField(write_only=True)
    is_verified = serializers.SerializerMethodField()

    class Meta:
        model = PayoutAccount
        fields = [
            "id",
            "operator",
            "msisdn",
            "msisdn_confirm",
            "is_verified",
            "is_default",
            "created_at",
        ]
        read_only_fields = ["id", "is_default", "created_at"]

    def get_is_verified(self, obj) -> bool:
        return obj.verified_at is not None

    def validate_msisdn(self, value):
        if value.country_code != 237:
            raise serializers.ValidationError(
                "Seuls les numéros camerounais (+237) peuvent recevoir un paiement."
            )
        return value

    def validate(self, attrs):
        if attrs.pop("msisdn_confirm") != attrs["msisdn"]:
            raise serializers.ValidationError(
                {"msisdn_confirm": ["Les deux numéros ne sont pas identiques."]}
            )
        return attrs


class PayoutAccountVerifySerializer(serializers.Serializer):
    otp_code = serializers.CharField(max_length=6, min_length=6)
