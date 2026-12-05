from django.contrib import admin
from django.utils.html import format_html
from unfold.decorators import display

from common.admin import SentaaModelAdmin

from .models import JobApplication
from .models import JobOffer
from .models import JobOfferFavorite


@admin.register(JobOffer)
class JobOfferAdmin(SentaaModelAdmin):
    list_display = (
        "title",
        "company_name",
        "company",
        "recruiter",
        "is_active",
        "applications_count",
        "created_at",
    )
    list_filter = ("is_active", "location")

    def applications_count(self, obj):
        return obj.applications.count()

    applications_count.short_description = "Candidatures"


@admin.register(JobApplication)
class JobApplicationAdmin(SentaaModelAdmin):
    list_display = ("job_title", "applicant", "status_label", "applied_at")
    list_filter = ("status",)

    def cv_link(self, obj):
        if obj.cv_file:
            return format_html(
                '<a href="{}" target="_blank">Voir le CV</a>', obj.cv_file.url
            )
        return "Aucun CV"

    readonly_fields = ("applied_at",)

    @display(description="Offre", ordering="job__title")
    def job_title(self, obj):
        return obj.job.title

    @display(
        description="Statut",
        ordering="status",
        label={
            "pending": "warning",
            "reviewed": "info",
            "accepted": "success",
            "rejected": "danger",
        },
    )
    def status_label(self, obj):
        return obj.status, obj.get_status_display()


@admin.register(JobOfferFavorite)
class JobOfferFavoriteAdmin(SentaaModelAdmin):
    list_display = ("user", "job_title", "created_at")
    readonly_fields = ("user", "job", "created_at")

    @display(description="Offre", ordering="job__title")
    def job_title(self, obj):
        return obj.job.title
