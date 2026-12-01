from django.contrib import admin
from unfold.decorators import display

from back_sentaa.dashboard import format_money
from common.admin import SaveChangedFieldsOnlyMixin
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

    # Consultation seule. Une commande est créée par l'API (montants calculés côté serveur),
    # change d'état via `OrderLifecycleService` et ne se supprime jamais.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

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
class PaymentTransactionAdmin(SaveChangedFieldsOnlyMixin, SentaaModelAdmin):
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
    # Journal financier : ni création ni suppression. Seule intervention manuelle permise,
    # remettre à zéro le compteur pour relancer la réconciliation d'une ligne `pending` ayant
    # une référence fournisseur. Sans effet sur les lignes `failed`, dont la relance est
    # bornée par leur nombre (escrow/tasks.py::_reinitiate_failed).
    editable_fields = ("reconciliation_attempts",)

    def get_readonly_fields(self, request, obj=None):
        # Liste blanche : tout nouveau champ du modèle est en lecture seule par défaut.
        return [
            field.name
            for field in self.model._meta.fields
            if not field.primary_key and field.name not in self.editable_fields
        ]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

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
