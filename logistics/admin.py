from django.contrib import admin
from unfold.decorators import display

from common.admin import SentaaModelAdmin
from common.admin import short_ref
from logistics.models import Delivery


@admin.register(Delivery)
class DeliveryAdmin(SentaaModelAdmin):
    list_display = (
        "tracking_number",
        "order_ref",
        "courier",
        "status_label",
        "created_at",
    )
    list_filter = ("status",)
    search_fields = ("tracking_number", "order__id")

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
