from django.contrib import admin
from unfold.admin import TabularInline
from unfold.decorators import display

from .models import Category
from .models import Listing
from .models import ListingFavorite
from .models import ListingImage
from .models import Offer
from back_sentaa.dashboard import format_money
from common.admin import SaveChangedFieldsOnlyMixin
from common.admin import SentaaModelAdmin
from common.images.admin import image_preview_html


class ListingImageInline(TabularInline):
    model = ListingImage
    extra = 1
    fields = ("image", "is_main", "image_preview")
    readonly_fields = ("image_preview",)

    @admin.display(description="Aperçu")
    def image_preview(self, obj):
        return image_preview_html(obj.image, height=80)


@admin.register(Category)
class CategoryAdmin(SentaaModelAdmin):
    list_display = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    fields = ("name", "slug", "icon", "icon_preview")
    readonly_fields = ("icon_preview",)

    @admin.display(description="Aperçu")
    def icon_preview(self, obj):
        return image_preview_html(obj.icon, height=80)


@admin.register(Listing)
class ListingAdmin(SaveChangedFieldsOnlyMixin, SentaaModelAdmin):
    list_display = (
        "title",
        "seller",
        "company",
        "category",
        "price_display",
        "quantity",
        "city",
        "status",
        "is_promoted",
        "created_at",
    )
    list_filter = ("status", "city", "category", "is_promoted")
    search_fields = ("title", "description", "seller__phone_number")
    list_editable = ("status", "is_promoted")
    inlines = [ListingImageInline]

    def get_readonly_fields(self, request, obj=None):
        # Le vendeur est le bénéficiaire du reversement de chaque commande (SPEC-04, R-44).
        readonly = super().get_readonly_fields(request, obj)
        return (*readonly, "seller") if obj else readonly

    @display(description="Prix", ordering="price")
    def price_display(self, obj):
        return format_money(obj.price)

    def view_on_site(self, obj):
        return f"/marketplace/listings/{obj.id}/"


@admin.register(Offer)
class OfferAdmin(SentaaModelAdmin):
    list_display = (
        "listing",
        "buyer",
        "price_display",
        "quantity",
        "status_label",
        "expires_at",
        "last_offered_by",
        "updated_at",
    )
    list_filter = ("status",)
    readonly_fields = (
        "listing",
        "buyer",
        "proposed_price",
        "quantity",
        # Rouvrir une offre peut heurter `unique_open_offer_per_buyer`, et l'accepter ici ne
        # lui donnerait pas de date de validité.
        "status",
        "accepted_at",
        "expires_at",
        "last_offered_by",
        "created_at",
    )

    @display(
        description="Statut",
        ordering="status",
        label={
            "pending": "warning",
            "countered": "info",
            "accepted": "success",
            "rejected": "danger",
        },
    )
    def status_label(self, obj):
        return obj.status, obj.get_status_display()

    @display(description="Prix proposé", ordering="proposed_price")
    def price_display(self, obj):
        return format_money(obj.proposed_price)


@admin.register(ListingFavorite)
class ListingFavoriteAdmin(SentaaModelAdmin):
    list_display = ("user", "listing", "created_at")
    readonly_fields = ("user", "listing", "created_at")
