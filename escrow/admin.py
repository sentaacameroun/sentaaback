from django.contrib import admin
from unfold.decorators import display

from back_sentaa.dashboard import format_money
from common.admin import SentaaModelAdmin
from common.admin import short_ref

from .models import Order
from .models import PaymentTransaction


@admin.register(Order)
class OrderAdmin(SentaaModelAdmin):
    list_display = (
        "reference",
        "buyer",
        "listing",
        "total_display",
        "status_label",
        "created_at",
    )
    list_filter = ("status", "created_at")
    search_fields = ("buyer__phone_number", "listing__title")

    readonly_fields = (
        "item_price",
        "service_fee",
        "total_amount",
        "buyer",
        "listing",
        "created_at",
    )

    @display(description="Référence")
    def reference(self, obj):
        return short_ref(obj.pk)

    @display(description="Montant total", ordering="total_amount")
    def total_display(self, obj):
        return format_money(obj.total_amount)

    @display(
        description="Statut",
        ordering="status",
        label={
            "pending": "warning",
            "paid_escrow": "info",
            "shipped": "info",
            "delivered": "info",
            "received": "info",
            "completed": "success",
            "disputed": "danger",
            "refunded": "danger",
        },
    )
    def status_label(self, obj):
        return obj.status, obj.get_status_display()


@admin.register(PaymentTransaction)
class PaymentTransactionAdmin(SentaaModelAdmin):
    list_display = (
        "order_ref",
        "amount_display",
        "transaction_type",
        "provider",
        "channel",
        "status_label",
        "external_ref",
        "created_at",
    )
    # `provider` : fournisseur ayant réellement traité la transaction (architecture
    # multi-provider, voir escrow/services/providers/) — filtrable pour distinguer les
    # transactions NotchPay des transactions KPay, utile lors d'un changement de
    # PAYMENT_PROVIDER.
    list_filter = ("transaction_type", "status", "provider", "channel")
    readonly_fields = (
        "order",
        "amount",
        "transaction_type",
        "provider",
        "channel",
        "phone_number",
        "status",
        "is_success",
        "external_ref",
        "raw_response",
        "created_at",
    )

    @display(description="Commande", ordering="order")
    def order_ref(self, obj):
        return short_ref(obj.order_id)

    @display(description="Montant", ordering="amount")
    def amount_display(self, obj):
        return format_money(obj.amount)

    @display(
        description="Statut",
        ordering="status",
        label={"pending": "warning", "successful": "success", "failed": "danger"},
    )
    def status_label(self, obj):
        return obj.status, obj.get_status_display()
