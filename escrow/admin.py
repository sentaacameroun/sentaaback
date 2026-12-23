from django import forms
from django.contrib import admin
from django.contrib import messages
from unfold.decorators import display

from back_sentaa.dashboard import format_money
from common.admin import SaveChangedFieldsOnlyMixin
from common.admin import SentaaModelAdmin
from common.admin import short_ref

from .models import Order
from .models import PaymentTransaction
from .models import Payout
from .services.payouts import attach_transfer
from .services.payouts import can_attach_transfer
from .services.payouts import fetch_transfer_to_attach
from .services.payouts import PayoutError
from .services.payouts import relaunch_payout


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
        "provider_reference",
        "created_at",
    )
    # `provider` : fournisseur ayant réellement traité la transaction (architecture
    # multi-provider, voir escrow/services/providers/) — filtrable pour distinguer les
    # transactions NotchPay des transactions KPay, utile lors d'un changement de
    # PAYMENT_PROVIDER.
    list_filter = ("transaction_type", "status", "provider", "channel")
    # Journal financier : ni création ni suppression. Seule intervention manuelle permise,
    # remettre à zéro le compteur pour relancer la réconciliation d'une collecte `pending`.
    # Un reversement se relance depuis `PayoutAdmin`.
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


class PayoutForm(forms.ModelForm):
    class Meta:
        model = Payout
        fields = ("provider_reference",)
        help_texts = {
            "provider_reference": (
                "Issue inconnue, ou échec à vérifier : si le transfert existe dans le "
                "tableau de bord du fournisseur, saisis sa référence (trf.…). Elle est "
                "contrôlée avant d'être enregistrée."
            )
        }

    attested = forms.BooleanField(
        label="Référence marchande contrôlée",
        required=False,
        help_text=(
            "À cocher seulement si le fournisseur ne renvoie pas la référence marchande et "
            "que tu l'as contrôlée toi-même dans son tableau de bord."
        ),
    )
    transfer = None

    def clean(self):
        cleaned = super().clean()
        reference = (cleaned.get("provider_reference") or "").strip()
        if reference:
            cleaned["provider_reference"] = reference
            try:
                self.transfer = fetch_transfer_to_attach(
                    self.instance, reference, attested=cleaned.get("attested", False)
                )
            except PayoutError as exc:
                self.add_error("provider_reference", str(exc))
        return cleaned


@admin.register(Payout)
class PayoutAdmin(SentaaModelAdmin):
    """Consultation, sauf deux interventions réservées à la permission `relaunch_payout` :
    relancer un reversement et rattacher un transfert dont la réponse a été perdue."""

    form = PayoutForm
    list_display = (
        "order_ref",
        "kind",
        "beneficiary",
        "amount_display",
        "status_label",
        "uncertain",
        "hold_reason",
        "attempts",
        "created_at",
    )
    list_filter = ("status", "uncertain", "hold_reason", "kind", "provider")
    search_fields = (
        "beneficiary__phone_number",
        "provider_reference",
        "idempotency_key",
    )
    actions = ["relaunch", "relaunch_not_sent"]

    def _can_attach(self, request, obj):
        return (
            self.has_change_permission(request, obj)
            and obj is not None
            and can_attach_transfer(obj)
        )

    def _model_fields(self):
        return [f.name for f in self.model._meta.fields if not f.primary_key]

    def get_readonly_fields(self, request, obj=None):
        readonly = self._model_fields()
        if self._can_attach(request, obj):
            readonly.remove("provider_reference")
        return readonly

    def get_fields(self, request, obj=None):
        fields = self._model_fields()
        if self._can_attach(request, obj):
            fields.insert(fields.index("provider_reference") + 1, "attested")
        return fields

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return self.has_relaunch_permission(request)

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm("escrow.view_payout")

    def has_relaunch_permission(self, request):
        return request.user.has_perm("escrow.relaunch_payout")

    def save_model(self, request, obj, form, change):
        # Jamais de `obj.save()` : il réécrirait un état modifié entre-temps par une tâche.
        if form.transfer is None:
            return
        try:
            attach_transfer(
                obj.pk,
                form.cleaned_data["provider_reference"],
                form.transfer,
                request.user,
            )
        except PayoutError as exc:
            self.message_user(request, str(exc), messages.ERROR)

    def _relaunch(self, request, queryset, confirmed_not_sent):
        done = 0
        for payout in queryset:
            try:
                relaunch_payout(
                    payout.pk, request.user, confirmed_not_sent=confirmed_not_sent
                )
            except PayoutError as exc:
                self.message_user(request, f"{payout} : {exc}", messages.ERROR)
                continue
            self.log_change(
                request,
                payout,
                (
                    "Relancé, aucun virement abouti d'après contrôle chez le fournisseur"
                    if confirmed_not_sent
                    else "Relancé"
                ),
            )
            done += 1
        if done:
            self.message_user(request, f"{done} reversement(s) relancé(s).")

    @admin.action(
        description="Relancer (reversements échoués)", permissions=["relaunch"]
    )
    def relaunch(self, request, queryset):
        self._relaunch(request, queryset, confirmed_not_sent=False)

    @admin.action(
        description="J'ai vérifié chez le fournisseur : aucun virement abouti, relancer",
        permissions=["relaunch"],
    )
    def relaunch_not_sent(self, request, queryset):
        self._relaunch(request, queryset, confirmed_not_sent=True)

    @display(description="Commande", ordering="order")
    def order_ref(self, obj):
        return short_ref(obj.order_id)

    @display(description="Montant", ordering="amount")
    def amount_display(self, obj):
        return format_money(obj.amount)

    @display(
        description="Statut",
        ordering="status",
        label={
            "requested": "info",
            "submitted": "warning",
            "succeeded": "success",
            "failed": "danger",
            "cancelled": "danger",
        },
    )
    def status_label(self, obj):
        return obj.status, obj.get_status_display()
