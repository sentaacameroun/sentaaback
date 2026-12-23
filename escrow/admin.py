from django import forms
from django.contrib import admin
from django.contrib import messages
from django.http import HttpResponseRedirect
from django.utils.html import format_html_join
from unfold.decorators import display

from back_sentaa.dashboard import format_money
from common.admin import SaveChangedFieldsOnlyMixin
from common.admin import SentaaModelAdmin
from common.admin import short_ref

from .models import Dispute
from .models import Order
from .models import PaymentTransaction
from .models import Payout
from .services.order_lifecycle import OrderLifecycleError
from .services.order_lifecycle import OrderLifecycleService
from .services.payouts import attach_transfer
from .services.payouts import can_attach_transfer
from .services.payouts import can_record_manual_refund
from .services.payouts import fetch_transfer_to_attach
from .services.payouts import PayoutError
from .services.payouts import record_manual_refund
from .services.payouts import relaunch_payout


class ServiceErrorMixin:
    """`save_model` délègue à un service qui peut refuser : on affiche alors son erreur, sans
    le message de succès de Django ni ligne dans l'historique des modifications."""

    def refuse_change(self, request, error):
        self.message_user(request, str(error), messages.ERROR)
        request.change_refused = True

    def log_change(self, request, obj, message):
        if not getattr(request, "change_refused", False):
            return super().log_change(request, obj, message)

    def response_change(self, request, obj):
        if getattr(request, "change_refused", False):
            return HttpResponseRedirect(request.path)
        return super().response_change(request, obj)


@admin.register(Order)
class OrderAdmin(SentaaModelAdmin):
    list_display = (
        "reference",
        "buyer",
        "listing",
        "quantity",
        "total_display",
        "status_label",
        "deadline_at",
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
            "completed": "success",
            "disputed": "danger",
            "refund_pending": "warning",
            "refunded": "danger",
            "cancelled": "danger",
        },
    )
    def status_label(self, obj):
        return obj.status, obj.get_status_display()


class DisputeForm(forms.ModelForm):
    class Meta:
        model = Dispute
        fields = ("decision", "resolution_note")
        help_texts = {
            "decision": (
                "Définitif : déclenche le virement au vendeur, ou le remboursement de "
                "l'acheteur (hors frais de livraison, le coursier ayant été payé)."
            ),
            "resolution_note": "Visible de l'acheteur et du vendeur.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Absents du formulaire quand il est en lecture seule.
        for field in self.fields.values():
            field.required = True


@admin.register(Dispute)
class DisputeAdmin(ServiceErrorMixin, SentaaModelAdmin):
    """Le staff lit le litige et le tranche, une seule fois, avec la permission
    `arbitrate_order`. La décision passe par `OrderLifecycleService.resolve_dispute`."""

    form = DisputeForm
    list_display = ("order_ref", "reason", "decision_label", "created_at")
    list_filter = (("decision", admin.EmptyFieldListFilter), "decision", "reason")
    search_fields = ("order__id", "order__buyer__phone_number")
    fields = (
        "order",
        "buyer",
        "seller",
        "amount",
        "reason",
        "description",
        "photos",
        "created_at",
        "decision",
        "resolution_note",
        "resolved_by",
        "resolved_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm("escrow.view_dispute")

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm("escrow.arbitrate_order") and (
            obj is None or not obj.decision
        )

    def get_readonly_fields(self, request, obj=None):
        editable = (
            ("decision", "resolution_note")
            if self.has_change_permission(request, obj)
            else ()
        )
        return [name for name in self.fields if name not in editable]

    def save_model(self, request, obj, form, change):
        # Jamais de `obj.save()` : la décision, son auteur et le virement sont enregistrés
        # ensemble par le service.
        try:
            OrderLifecycleService.resolve_dispute(
                obj.order_id,
                request.user,
                decision=form.cleaned_data["decision"],
                note=form.cleaned_data["resolution_note"],
            )
        except OrderLifecycleError as exc:
            self.refuse_change(request, exc)

    @display(description="Commande", ordering="order")
    def order_ref(self, obj):
        return short_ref(obj.order_id)

    @display(description="Acheteur")
    def buyer(self, obj):
        return obj.order.buyer

    @display(description="Vendeur")
    def seller(self, obj):
        return obj.order.listing.seller

    @display(description="Montant payé")
    def amount(self, obj):
        return format_money(obj.order.total_amount)

    @display(description="Photos")
    def photos(self, obj):
        links = [(item.image.url, n) for n, item in enumerate(obj.images.all(), 1)]
        return (
            format_html_join(
                " · ", '<a href="{}" target="_blank" rel="noopener">Photo {}</a>', links
            )
            or "Aucune"
        )

    @display(
        description="Décision",
        ordering="decision",
        label={"": "warning", "release": "success", "refund": "danger"},
    )
    def decision_label(self, obj):
        return obj.decision, obj.get_decision_display() or "À trancher"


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
    manual_reference = forms.CharField(
        label="Remboursement fait à la main : référence",
        required=False,
        max_length=150,
        help_text=(
            "Seulement si l'acheteur a DÉJÀ été remboursé hors de l'application : clôt le "
            "remboursement sans envoyer d'argent."
        ),
    )
    manual_note = forms.CharField(
        label="Remboursement fait à la main : justification",
        required=False,
        max_length=1000,
        help_text="Comment, vers quel numéro, et pourquoi.",
    )
    manual_confirmed = forms.BooleanField(
        label="Aucun virement abouti chez le fournisseur",
        required=False,
        help_text=(
            "Pour un remboursement « à vérifier » : à cocher après contrôle dans le tableau "
            "de bord du fournisseur."
        ),
    )
    transfer = None

    def clean(self):
        cleaned = super().clean()
        manual = bool(cleaned.get("manual_reference"))
        if manual != bool(cleaned.get("manual_note")):
            raise forms.ValidationError(
                "Un remboursement fait à la main demande une référence et une justification."
            )
        if manual:
            # Le champ peut être prérempli par une tentative passée : seul un changement
            # exprime l'intention de rattacher un transfert.
            if "provider_reference" in self.changed_data:
                raise forms.ValidationError(
                    "Rattache un transfert OU déclare un remboursement manuel, pas les deux."
                )
            return cleaned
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
class PayoutAdmin(ServiceErrorMixin, SentaaModelAdmin):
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
        if (
            obj is not None
            and can_record_manual_refund(obj)
            and self.has_change_permission(request, obj)
        ):
            fields += ["manual_reference", "manual_note", "manual_confirmed"]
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
        try:
            if form.cleaned_data.get("manual_reference"):
                record_manual_refund(
                    obj.pk,
                    request.user,
                    reference=form.cleaned_data["manual_reference"],
                    note=form.cleaned_data["manual_note"],
                    confirmed_not_sent=form.cleaned_data["manual_confirmed"],
                )
            elif form.transfer is not None:
                attach_transfer(
                    obj.pk,
                    form.cleaned_data["provider_reference"],
                    form.transfer,
                    request.user,
                )
        except PayoutError as exc:
            self.refuse_change(request, exc)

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
