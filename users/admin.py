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
from rest_framework_simplejwt.token_blacklist.admin import BlacklistedTokenAdmin
from rest_framework_simplejwt.token_blacklist.admin import OutstandingTokenAdmin
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from unfold.decorators import display
from unfold.forms import AdminPasswordChangeForm

from common.admin import SentaaModelAdmin
from common.images.admin import image_preview_html
from users.forms import SentaaUserChangeForm
from users.forms import SentaaUserCreationForm
from users.models import User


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
        "newsletter_opt_in",
    )

    search_fields = ("phone_number", "first_name", "last_name", "email")
    readonly_fields = ("date_joined", "last_login", "courier_id_document_preview")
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
                    "is_staff",
                    "is_superuser",
                ),
            },
        ),
        ("Dates importantes", {"fields": ("last_login", "date_joined")}),
    )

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

    @admin.action(description="Approuver comme coursier (is_courier=True)")
    def approve_courier_applications(self, request, queryset):
        updated = queryset.update(
            is_courier=True, courier_application_status="approved"
        )
        self.message_user(
            request, f"{updated} utilisateur(s) approuvé(s) comme coursier."
        )

    @admin.action(description="Refuser la candidature coursier")
    def reject_courier_applications(self, request, queryset):
        updated = queryset.exclude(is_courier=True).update(
            courier_application_status="rejected"
        )
        self.message_user(request, f"{updated} candidature(s) refusée(s).")


# --- Admins fournis par Django et des paquets tiers -------------------------------------
# Ré-enregistrés avec la base Unfold, en conservant leur comportement et leurs permissions.
def _restyle(model, original_admin):
    admin.site.unregister(model)
    admin.site.register(
        model,
        type(original_admin.__name__, (original_admin, SentaaModelAdmin), {}),
    )


for _model, _admin in (
    (Group, GroupAdmin),
    (AccessAttempt, AccessAttemptAdmin),
    (AccessLog, AccessLogAdmin),
    (AccessFailureLog, AccessFailureLogAdmin),
    (OutstandingToken, OutstandingTokenAdmin),
    (BlacklistedToken, BlacklistedTokenAdmin),
):
    _restyle(_model, _admin)
