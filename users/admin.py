from axes.admin import AccessAttemptAdmin
from axes.admin import AccessFailureLogAdmin
from axes.admin import AccessLogAdmin
from axes.models import AccessAttempt
from axes.models import AccessFailureLog
from axes.models import AccessLog
from django.contrib import admin
from django.contrib.auth.admin import GroupAdmin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group
from django.db.models import Q
from rest_framework_simplejwt.token_blacklist.admin import BlacklistedTokenAdmin
from rest_framework_simplejwt.token_blacklist.admin import OutstandingTokenAdmin
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from unfold.decorators import display
from unfold.forms import AdminPasswordChangeForm

from common.admin import SentaaModelAdmin
from common.admin import SuperuserOnlyMixin
from common.images.admin import image_preview_html
from users.forms import SentaaUserChangeForm
from users.forms import SentaaUserCreationForm
from users.models import PayoutAccount
from users.models import User
from users.services.sessions import close_sessions


@admin.register(User)
class CustomUserAdmin(UserAdmin, SentaaModelAdmin):
    form = SentaaUserChangeForm
    add_form = SentaaUserCreationForm
    change_password_form = AdminPasswordChangeForm
    # Le `add_fieldsets` hérité de Django référence `username`, absent de ce modèle.
    add_fieldsets = (
        (
            None,
            {
                "fields": (
                    "phone_number",
                    "first_name",
                    "last_name",
                    "password1",
                    "password2",
                ),
            },
        ),
    )

    list_display = (
        "phone_number",
        "first_name",
        "last_name",
        "email",
        "is_seller",
        "is_recruiter",
        "is_courier",
        "courier_status_label",
        "is_staff",
        "is_active",
    )

    list_filter = (
        "is_seller",
        "is_recruiter",
        "is_courier",
        "courier_application_status",
        "is_staff",
        "is_active",
        "registration_pending",
        ("deletion_requested_at", admin.EmptyFieldListFilter),
        "newsletter_opt_in",
    )

    search_fields = ("phone_number", "first_name", "last_name", "email")
    readonly_fields = (
        "date_joined",
        "last_login",
        "courier_id_document_preview",
        "registration_pending",
        "deletion_requested_at",
    )
    fieldsets = (
        (None, {"fields": ("phone_number", "password")}),
        (
            "Infos Personnelles",
            {"fields": ("first_name", "last_name", "email", "newsletter_opt_in")},
        ),
        (
            "Rôles & Permissions",
            {
                "fields": (
                    "is_seller",
                    "is_recruiter",
                    "is_courier",
                    "courier_application_status",
                    "courier_id_document_preview",
                    "is_active",
                    "registration_pending",
                    "deletion_requested_at",
                    "is_staff",
                    "is_superuser",
                ),
            },
        ),
        ("Dates importantes", {"fields": ("last_login", "date_joined")}),
    )

    # Seul un superutilisateur attribue les droits d'accès à l'admin et gère les comptes
    # staff. Sinon, `change_user` suffirait à devenir superutilisateur, directement ou en
    # changeant le mot de passe d'un compte plus privilégié.
    @staticmethod
    def _is_protected_from(request, obj):
        return (
            not request.user.is_superuser
            and obj is not None
            and (obj.is_staff or obj.is_superuser)
        )

    def get_readonly_fields(self, request, obj=None):
        readonly = super().get_readonly_fields(request, obj)
        if request.user.is_superuser:
            return readonly
        readonly = (*readonly, "is_staff", "is_superuser")
        if obj is not None and not request.user.has_perm("users.change_identity"):
            # L'email ouvre le compte : le changer, c'est pouvoir s'y connecter puis en
            # détourner les reversements. Réservé au support qui a vérifié l'identité.
            readonly += ("email", "phone_number")
        if obj is not None and obj.pk == request.user.pk:
            # Un staff n'approuve pas sa propre candidature de coursier (SPEC-04, R-44).
            readonly += ("is_courier", "courier_application_status")
        return readonly

    def save_model(self, request, obj, form, change):
        activation_changed = change and "is_active" in form.changed_data
        if activation_changed:
            # La décision du staff remplace l'inscription à vérifier ou la suppression
            # demandée, sinon le membre pourrait se réactiver seul.
            obj.registration_pending = False
            obj.deletion_requested_at = None
        super().save_model(request, obj, form, change)
        if activation_changed and not obj.is_active:
            close_sessions(obj.pk)

    def has_change_permission(self, request, obj=None):
        # Un staff peut toujours modifier sa propre fiche (hors droits d'accès).
        if self._is_protected_from(request, obj) and obj.pk != request.user.pk:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if self._is_protected_from(request, obj):
            return False
        return super().has_delete_permission(request, obj)

    @display(
        description="Candidature coursier",
        ordering="courier_application_status",
        label={
            "none": "info",
            "pending": "warning",
            "approved": "success",
            "rejected": "danger",
        },
    )
    def courier_status_label(self, obj):
        return (
            obj.courier_application_status,
            obj.get_courier_application_status_display(),
        )

    @admin.display(description="Pièce d'identité coursier")
    def courier_id_document_preview(self, obj):
        return image_preview_html(obj.courier_id_document, signed=True, height=200)

    ordering = ("-date_joined",)
    actions = ["approve_courier_applications", "reject_courier_applications"]

    # `update()` contourne les droits par objet : ils sont réappliqués ici.
    @staticmethod
    def _editable_accounts(request, queryset):
        if request.user.is_superuser:
            return queryset
        return queryset.exclude(Q(is_staff=True) | Q(is_superuser=True))

    @admin.action(
        description="Approuver comme coursier (is_courier=True)",
        permissions=["change"],
    )
    def approve_courier_applications(self, request, queryset):
        updated = self._editable_accounts(request, queryset).update(
            is_courier=True, courier_application_status="approved"
        )
        self.message_user(
            request, f"{updated} utilisateur(s) approuvé(s) comme coursier."
        )

    @admin.action(description="Refuser la candidature coursier", permissions=["change"])
    def reject_courier_applications(self, request, queryset):
        updated = (
            self._editable_accounts(request, queryset)
            .exclude(is_courier=True)
            .update(courier_application_status="rejected")
        )
        self.message_user(request, f"{updated} candidature(s) refusée(s).")


@admin.register(PayoutAccount)
class PayoutAccountAdmin(SentaaModelAdmin):
    """Consultation seule : changer un compte ici détournerait des reversements. Seul le
    titulaire le modifie, avec un code envoyé sur le numéro ou à son email."""

    list_display = (
        "user",
        "operator",
        "msisdn",
        "verified_at",
        "verified_by",
        "is_default",
    )
    list_filter = ("operator", "is_default", "verified_by")
    search_fields = ("msisdn", "user__phone_number", "user__last_name")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# --- Admins fournis par Django et des paquets tiers -------------------------------------
# Ré-enregistrés avec la base Unfold, en conservant leur comportement et leurs permissions.
def _restyle(model, *bases):
    admin.site.unregister(model)
    admin.site.register(model, type(bases[-1].__name__, (*bases, SentaaModelAdmin), {}))


class HiddenTokenMixin:
    """Le jeton de rafraîchissement ouvre la session de son titulaire : jamais affiché."""

    exclude = ("token",)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return [name for name in fields if name != "token"]


for _model, *_bases in (
    # Modifier un groupe permet de s'accorder n'importe quelle permission.
    (Group, SuperuserOnlyMixin, GroupAdmin),
    (AccessAttempt, AccessAttemptAdmin),
    (AccessLog, AccessLogAdmin),
    (AccessFailureLog, AccessFailureLogAdmin),
    (
        OutstandingToken,
        SuperuserOnlyMixin,
        HiddenTokenMixin,
        OutstandingTokenAdmin,
    ),
    (BlacklistedToken, SuperuserOnlyMixin, BlacklistedTokenAdmin),
):
    _restyle(_model, *_bases)
