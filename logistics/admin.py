from django.contrib import admin
from unfold.decorators import display

from common.admin import SaveChangedFieldsOnlyMixin
from common.admin import SentaaModelAdmin
from common.admin import short_ref
from logistics.models import Delivery


@admin.register(Delivery)
class DeliveryAdmin(SaveChangedFieldsOnlyMixin, SentaaModelAdmin):
    list_display = (
        "tracking_number",
        "order_ref",
        "courier",
        "status_label",
        "created_at",
    )
    list_filter = ("status",)
    search_fields = ("tracking_number", "order__id")
    # Le statut, le coursier et le code pilotent des paiements : ils ne changent que par
    # l'API (claim, assign, update-status, confirm-delivery). Seules ces informations
    # sans effet sur l'argent restent modifiables ici.
    editable_fields = (
        "notes",
        "estimated_arrival",
        "pickup_latitude",
        "pickup_longitude",
        "destination_latitude",
        "destination_longitude",
    )

    def get_readonly_fields(self, request, obj=None):
        return [
            field.name
            for field in self.model._meta.fields
            if not field.primary_key and field.name not in self.editable_fields
        ]

    # Une livraison est créée automatiquement au paiement de la commande. La supprimer puis
    # la recréer changerait la clé d'idempotence du reversement coursier.
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @display(description="Commande", ordering="order")
    def order_ref(self, obj):
        return short_ref(obj.order_id)

    @display(
        description="Statut",
        ordering="status",
        label={
            "pending_assignment": "warning",
            "assigned": "info",
            "picked_up": "info",
            "in_transit": "info",
            "delivered": "success",
            "failed": "danger",
        },
    )
    def status_label(self, obj):
        return obj.status, obj.get_status_display()
