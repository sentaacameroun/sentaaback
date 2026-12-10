from decimal import Decimal
from decimal import ROUND_CEILING

from rest_framework import serializers

from .models import Order
from .services.providers import active_provider_supports_hosted_page
from .models import PaymentTransaction
from logistics.geo import haversine_km
from marketplace.models import Offer

# Barème de livraison calculé côté serveur — jamais fourni par le client (voir
# .claude/rules/escrow-core.md : ne jamais faire confiance à un montant envoyé par le
# client). Forfait de base + tarif au km sur la distance vendeur → destination. La logique
# métier définitive reste une question ouverte (REFACTOR_PLAN.md §3) ; ce barème est un
# défaut sûr, l'essentiel du correctif est que le champ soit read_only et recalculé ici.
SHIPPING_BASE_FEE = Decimal("500")
SHIPPING_FEE_PER_KM = Decimal("100")
SERVICE_FEE_RATE = Decimal("0.03")


def round_up_xaf(amount):
    """Arrondi d'un frais à l'entier XAF supérieur (SPEC-03, R-28 ; décision du
    développeur, 2026-12-04) : le XAF n'a pas de sous-unité, et la plateforme ne perd
    jamais de centimes. Les montants envoyés aux fournisseurs sont ensuite garantis entiers
    (`escrow.services.providers.to_xaf_units`)."""
    return Decimal(amount).quantize(Decimal("1"), rounding=ROUND_CEILING)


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

    class Meta:
        model = Order
        fields = "__all__"
        read_only_fields = [field.name for field in Order._meta.concrete_fields]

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
    Création d'une commande par l'acheteur. Seuls l'annonce et le point de livraison sont
    lus depuis l'entrée ; ils ne sont plus modifiables ensuite (SPEC-04, décision 1 :
    changer de destination = annuler et recréer). Tous les montants, l'acheteur, le statut
    et l'offre sont fixés côté serveur. La réponse reprend la forme de `OrderSerializer`.
    """

    class Meta:
        model = Order
        fields = [
            "listing",
            "destination_latitude",
            "destination_longitude",
            "destination_label",
        ]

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
        if listing.status != "active":
            raise serializers.ValidationError("Cet article n'est plus disponible.")
        price, _ = self._resolve_price(listing)
        if price != price.to_integral_value():
            # Le XAF n'a pas de sous-unité (SPEC-03, R-28) : une commande à 1000,50 ne
            # pourrait jamais être payée (`to_xaf_units` refuse les centimes).
            raise serializers.ValidationError(
                "Le prix de l'article doit être un montant entier en FCFA."
            )
        return data

    def _resolve_price(self, listing):
        """Prix retenu et offre associée : une négociation acceptée (marketplace.Offer)
        prime sur le prix catalogue."""
        accepted_offer = Offer.objects.filter(
            listing=listing, buyer=self.context["request"].user, status="accepted"
        ).first()
        price = accepted_offer.proposed_price if accepted_offer else listing.price
        return Decimal(price), accepted_offer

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

    def create(self, validated_data):
        listing = validated_data["listing"]
        buyer = self.context["request"].user
        price, accepted_offer = self._resolve_price(listing)

        service_fee = round_up_xaf(price * SERVICE_FEE_RATE)
        # `shipping_fee` n'est pas un champ d'entrée : recalculé côté serveur, jamais lu
        # depuis l'entrée client (voir `Meta.fields`).
        shipping_fee = self._compute_shipping_fee(listing, validated_data)
        total = price + service_fee + shipping_fee

        return Order.objects.create(
            **validated_data,
            buyer=buyer,
            offer=accepted_offer,
            item_price=price,
            service_fee=service_fee,
            shipping_fee=shipping_fee,
            total_amount=total
        )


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
