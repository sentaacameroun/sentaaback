from decimal import Decimal
from decimal import ROUND_CEILING

from django.db import transaction
from rest_framework import serializers

from .models import Dispute
from .models import Order
from .models import PaymentTransaction
from .services.order_lifecycle import OrderLifecycleService
from .services.providers import active_provider_supports_hosted_page
from common.images.validators import ImageFileValidator
from logistics.geo import haversine_km
from marketplace import stock
from marketplace.models import Offer

# Barème de livraison calculé côté serveur — jamais fourni par le client (voir
# .claude/rules/escrow-core.md : ne jamais faire confiance à un montant envoyé par le
# client). Forfait de base + tarif au km sur la distance vendeur → destination. La logique
# métier définitive reste une question ouverte (REFACTOR_PLAN.md §3) ; ce barème est un
# défaut sûr, l'essentiel du correctif est que le champ soit read_only et recalculé ici.
SHIPPING_BASE_FEE = Decimal("500")
SHIPPING_FEE_PER_KM = Decimal("100")
SERVICE_FEE_RATE = Decimal("0.03")
# Au-delà, le total ne tient plus dans les colonnes `max_digits=12, decimal_places=2`.
MAX_ORDER_TOTAL = Decimal("9999999999")

MAX_DISPUTE_IMAGES = 5


def round_up_xaf(amount):
    """Arrondi d'un frais à l'entier XAF supérieur (SPEC-03, R-28 ; décision du
    développeur, 2026-12-04) : le XAF n'a pas de sous-unité, et la plateforme ne perd
    jamais de centimes. Les montants envoyés aux fournisseurs sont ensuite garantis entiers
    (`escrow.services.providers.to_xaf_units`)."""
    return Decimal(amount).quantize(Decimal("1"), rounding=ROUND_CEILING)


class DisputeSerializer(serializers.ModelSerializer):
    """Vue de l'acheteur et du vendeur. L'identité du membre du staff n'est pas exposée."""

    images = serializers.SerializerMethodField()

    class Meta:
        model = Dispute
        fields = [
            "id",
            "reason",
            "description",
            "images",
            "decision",
            "resolution_note",
            "resolved_at",
            "created_at",
        ]
        read_only_fields = fields

    def get_images(self, obj) -> list[str]:
        """URL signées, à durée courte."""
        request = self.context.get("request")
        urls = [item.image.url for item in obj.images.all()]
        return [request.build_absolute_uri(url) for url in urls] if request else urls


class DisputeCreateSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(choices=Dispute.Reason.choices)
    description = serializers.CharField(max_length=2000)
    images = serializers.ListField(
        child=serializers.FileField(
            validators=[ImageFileValidator(max_bytes=5 * 1024 * 1024)]
        ),
        max_length=MAX_DISPUTE_IMAGES,
        required=False,
        default=list,
    )


class OrderSerializer(serializers.ModelSerializer):
    """
    Lecture seule. Une commande n'est jamais modifiée via l'API générique (SPEC-04, R-03) :
    `listing` détermine le bénéficiaire du reversement, et toute évolution passe par une
    action dédiée et `OrderLifecycleService`. La création utilise `OrderCreateSerializer`.
    """

    listing_title = serializers.ReadOnlyField(source="listing.title")
    listing_image = serializers.SerializerMethodField()
    seller = serializers.ReadOnlyField(source="listing.seller_id")
    seller_name = serializers.ReadOnlyField(source="listing.seller.first_name")
    unit_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True
    )
    dispute = DisputeSerializer(read_only=True, allow_null=True, default=None)

    class Meta:
        model = Order
        exclude = ["holds_stock"]
        read_only_fields = [
            field.name
            for field in Order._meta.concrete_fields
            if field.name != "holds_stock"
        ]

    def get_listing_image(self, obj):
        image = (
            obj.listing.images.filter(is_main=True).first()
            or obj.listing.images.first()
        )
        if not image:
            return None
        request = self.context.get("request")
        url = image.image.url
        return request.build_absolute_uri(url) if request else url


class OrderCreateSerializer(serializers.ModelSerializer):
    """
    Création d'une commande par l'acheteur. Seuls l'annonce, la quantité et le point de
    livraison sont lus depuis l'entrée ; ils ne sont plus modifiables ensuite (SPEC-04, décision 1 :
    changer de destination = annuler et recréer). Tous les montants, l'acheteur, le statut
    et l'offre sont fixés côté serveur. La réponse reprend la forme de `OrderSerializer`.
    """

    class Meta:
        model = Order
        fields = [
            "listing",
            "quantity",
            "destination_latitude",
            "destination_longitude",
            "destination_label",
        ]
        extra_kwargs = {
            "quantity": {"min_value": 1},
            # Coordonnées réelles : les frais de livraison en sont déduits.
            "destination_latitude": {"min_value": -90, "max_value": 90},
            "destination_longitude": {"min_value": -180, "max_value": 180},
        }

    def to_representation(self, instance):
        return OrderSerializer(instance, context=self.context).data

    def validate(self, data):
        listing = data.get("listing")
        if listing is None:
            raise serializers.ValidationError({"listing": "Ce champ est obligatoire."})
        if listing.seller == self.context["request"].user:
            raise serializers.ValidationError(
                "Vous ne pouvez pas acheter votre propre article."
            )
        return data

    def _resolve_unit_price(self, listing, quantity):
        """Prix unitaire retenu et offre associée : une offre acceptée, encore valable et
        jamais utilisée (marketplace.Offer) prime sur le prix catalogue."""
        offer = Offer.usable_for(
            listing=listing, buyer=self.context["request"].user, quantity=quantity
        )
        price = Decimal(offer.proposed_price if offer else listing.price)
        if price != price.to_integral_value():
            # Le XAF n'a pas de sous-unité (SPEC-03, R-28) : une commande à 1000,50 ne
            # pourrait jamais être payée (`to_xaf_units` refuse les centimes).
            raise serializers.ValidationError(
                "Le prix de l'article doit être un montant entier en FCFA."
            )
        return price, offer

    def _compute_shipping_fee(self, listing, validated_data):
        # Distance vendeur → point de livraison. Si l'une des coordonnées manque
        # (vendeur sans position, ou commande sans destination GPS), on retombe sur le
        # forfait de base plutôt que d'exposer un montant nul manipulable.
        seller = listing.seller
        dest_lat = validated_data.get("destination_latitude")
        dest_lon = validated_data.get("destination_longitude")
        if None in (seller.latitude, seller.longitude, dest_lat, dest_lon):
            return SHIPPING_BASE_FEE

        distance_km = haversine_km(
            seller.latitude, seller.longitude, dest_lat, dest_lon
        )
        # haversine_km renvoie un float : passer par str() pour une conversion Decimal
        # exacte (jamais float * Decimal sur de l'argent).
        fee = SHIPPING_BASE_FEE + SHIPPING_FEE_PER_KM * Decimal(str(distance_km))
        return round_up_xaf(fee)

    @transaction.atomic
    def create(self, validated_data):
        quantity = validated_data.pop("quantity", 1)
        # Verrou avant toute lecture du prix, du stock et de l'offre : l'annonce a pu
        # changer depuis la validation, et deux acheteurs peuvent viser la dernière unité.
        listing = stock.lock_listing(validated_data.pop("listing").pk)
        unit_price, accepted_offer = self._resolve_unit_price(listing, quantity)
        price = unit_price * quantity

        service_fee = round_up_xaf(price * SERVICE_FEE_RATE)
        # `shipping_fee` n'est pas un champ d'entrée : recalculé côté serveur, jamais lu
        # depuis l'entrée client (voir `Meta.fields`). Un trajet, quelle que soit la quantité.
        shipping_fee = self._compute_shipping_fee(listing, validated_data)
        total = price + service_fee + shipping_fee

        if total > MAX_ORDER_TOTAL:
            raise serializers.ValidationError(
                "Le montant de la commande est trop élevé."
            )

        try:
            return OrderLifecycleService.place(
                listing=listing,
                quantity=quantity,
                buyer=self.context["request"].user,
                offer=accepted_offer,
                item_price=price,
                service_fee=service_fee,
                shipping_fee=shipping_fee,
                total_amount=total,
                **validated_data,
            )
        except stock.OutOfStock as exc:
            message = (
                f"Il ne reste que {exc.available} exemplaire(s) de cet article."
                if exc.available
                else "Cet article n'est plus disponible."
            )
            raise serializers.ValidationError(message) from None


class InitiatePaymentSerializer(serializers.Serializer):
    """
    Deux façons d'initier un paiement (voir escrow/services/providers/ — seul KPay
    distingue vraiment les deux modes ; NotchPay reste toujours en page hébergée) :

    - `phone_number` + `channel` fournis ensemble : paiement direct (push USSD chez KPay,
      pré-remplissage chez NotchPay qui n'a pas de mode USSD).
    - Aucun des deux fourni : mode page hébergée explicite (KPay : mode GATEWAY — Mobile
      Money **et** cartes bancaires/PayPal sur la même page, l'acheteur choisit sur place).
      `return_url` devient alors obligatoire : c'est le frontend (deep link app ou page web,
      propre à son propre schéma) qui la fournit, pas le backend.
    """

    phone_number = serializers.CharField(
        max_length=20, required=False, allow_blank=False
    )
    channel = serializers.ChoiceField(
        choices=PaymentTransaction.CHANNELS, required=False
    )
    return_url = serializers.URLField(required=False)
    cancel_url = serializers.URLField(required=False)

    def validate(self, attrs):
        has_channel = bool(attrs.get("channel"))
        has_phone = bool(attrs.get("phone_number"))
        if has_channel != has_phone:
            raise serializers.ValidationError(
                "phone_number et channel doivent être fournis ensemble (paiement direct), "
                "ou omis tous les deux (page hébergée)."
            )
        if not has_channel and not active_provider_supports_hosted_page():
            # NotchPay : paiement par invite sur le téléphone uniquement, jamais de page
            # hébergée. Sans numéro ni opérateur, il n'y a rien à pousser.
            raise serializers.ValidationError(
                "phone_number et channel sont obligatoires : le paiement se valide par "
                "une invite sur votre téléphone Mobile Money."
            )
        if not has_channel and not attrs.get("return_url"):
            raise serializers.ValidationError(
                "return_url est obligatoire pour un paiement par page hébergée (sans "
                "phone_number/channel)."
            )
        return attrs
