import uuid

from cloudinary.models import CloudinaryField
from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.contrib.auth.models import BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from phonenumber_field.modelfields import PhoneNumberField

from common.images.validators import ImageFileValidator


def courier_document_public_id(instance):
    return f"{settings.CLOUDINARY_FOLDER_PREFIX}/users/courier_docs/{instance.id}"


class CustomUserManager(BaseUserManager):
    def pending(self):
        """Inscriptions dont l'email n'a pas encore été vérifié."""
        return self.filter(is_active=False, registration_pending=True)

    def leaving(self):
        """Suppression demandée, encore annulable en se reconnectant."""
        return self.filter(is_active=False, deletion_requested_at__isnull=False)

    def create_user(self, phone_number, password=None, **extra_fields):
        if not phone_number:
            raise ValueError("Le numéro de téléphone est requis")
        user = self.model(phone_number=phone_number, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, phone_number, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        return self.create_user(phone_number, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    phone_number = PhoneNumberField(unique=True, db_index=True)
    first_name = models.CharField(max_length=50)
    last_name = models.CharField(max_length=50)
    email = models.EmailField(blank=True, null=True, unique=True)
    newsletter_opt_in = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    # Distingue une inscription à vérifier d'un compte désactivé par le staff : seule la
    # première s'active avec un code (users/services/accounts.py).
    registration_pending = models.BooleanField(
        "inscription à vérifier", default=False, editable=False
    )
    # Suppression demandée par le membre (users/services/deletion.py). De même, le distingue
    # d'un compte désactivé par le staff : lui seul se réactive en se reconnectant.
    deletion_requested_at = models.DateTimeField(
        "suppression demandée le", null=True, blank=True, editable=False
    )
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(auto_now_add=True)

    is_seller = models.BooleanField(default=False)
    is_recruiter = models.BooleanField(default=False)
    is_courier = models.BooleanField(default=False)

    latitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    longitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    location_updated_at = models.DateTimeField(null=True, blank=True)

    is_available = models.BooleanField(default=False)

    COURIER_APPLICATION_CHOICES = (
        ("none", "Aucune demande"),
        ("pending", "En attente de validation"),
        ("approved", "Approuvée"),
        ("rejected", "Refusée"),
    )
    courier_application_status = models.CharField(
        max_length=10, choices=COURIER_APPLICATION_CHOICES, default="none"
    )

    COURIER_VEHICLE_CHOICES = (
        ("moto", "Moto"),
        ("velo", "Vélo"),
        ("voiture", "Voiture"),
    )

    courier_vehicle_type = models.CharField(
        max_length=10, choices=COURIER_VEHICLE_CHOICES, blank=True
    )

    courier_id_document = CloudinaryField(
        resource_type="image",
        type="authenticated",
        public_id=courier_document_public_id,
        overwrite=True,
        invalidate=True,
        unique_filename=False,
        use_filename=False,
        allowed_formats=["jpg", "jpeg", "png", "webp"],
        validators=[ImageFileValidator(max_bytes=5 * 1024 * 1024)],
        null=True,
        blank=True,
        help_text=(
            "Pièce d'identité pour la candidature coursier. Stockée sur Cloudinary en "
            "accès restreint (non public)."
        ),
    )

    objects = CustomUserManager()

    USERNAME_FIELD = "phone_number"
    REQUIRED_FIELDS = ["first_name", "last_name"]

    class Meta:
        verbose_name = "Utilisateur"
        ordering = ["-date_joined"]
        permissions = [
            ("change_identity", "Peut corriger l'email ou le téléphone d'un membre")
        ]

    def _normalize_email(self):
        # L'email ouvre le compte : « Awa@… » et « awa@… » sont la même adresse.
        self.email = (self.email or "").strip().lower() or None

    def clean(self):
        super().clean()
        self._normalize_email()

    def save(self, *args, **kwargs):
        self._normalize_email()
        super().save(*args, **kwargs)

    def __str__(self):
        if self.first_name and self.last_name:
            return f"{self.first_name} {self.last_name} ({self.phone_number})"
        return str(self.phone_number)


class PayoutAccount(models.Model):
    """
    Compte Mobile Money sur lequel un vendeur ou un livreur est payé (SPEC-02), distinct du
    numéro de téléphone. L'opérateur est déclaré par l'utilisateur (la portabilité rend le
    préfixe peu fiable). Un code confirme le compte : `verified_by` dit s'il a été envoyé sur
    le numéro (« sms », qui le prouve) ou à l'email du titulaire (« email », qui prouve
    seulement que la demande vient de lui, faute de budget SMS).

    Numéro et opérateur ne changent jamais : un nouveau numéro est un nouveau compte, pour
    que les reversements passés gardent leur destination réelle.
    """

    OPERATORS = (("mtn", "MTN MoMo"), ("orange", "Orange Money"))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="payout_accounts",
        verbose_name="utilisateur",
    )
    operator = models.CharField("opérateur", max_length=10, choices=OPERATORS)
    msisdn = PhoneNumberField("numéro")
    VERIFICATION_CHANNELS = (
        ("sms", "SMS sur ce numéro"),
        ("email", "Email du titulaire"),
    )
    verified_at = models.DateTimeField("vérifié le", null=True, blank=True)
    verified_by = models.CharField(
        "vérifié par", max_length=5, choices=VERIFICATION_CHANNELS, blank=True
    )
    is_default = models.BooleanField("compte actif", default=False)
    created_at = models.DateTimeField("créé le", auto_now_add=True)

    class Meta:
        verbose_name = "compte de paiement"
        verbose_name_plural = "comptes de paiement"
        ordering = ["-is_default", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "operator", "msisdn"],
                name="unique_payout_account_per_user",
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(is_default=True),
                name="unique_default_payout_account",
            ),
            models.CheckConstraint(
                check=models.Q(is_default=False) | models.Q(verified_at__isnull=False),
                name="default_payout_account_is_verified",
            ),
        ]

    def __str__(self):
        return f"{self.get_operator_display()} {self.msisdn}"
