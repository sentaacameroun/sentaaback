from rest_framework import serializers

from common.images.fields import CloudinaryImageField
from escrow.models import Order
from marketplace.models import Category
from marketplace.models import Listing
from marketplace.models import ListingImage
from marketplace.models import Offer


def validate_price(value):
    """Prix d'une annonce ou d'une offre : le XAF n'a pas de sous-unité, et une commande à
    1000,50 serait refusée (SPEC-03, R-28)."""
    if value <= 0:
        raise serializers.ValidationError("Le prix doit être supérieur à zéro.")
    if value != value.to_integral_value():
        raise serializers.ValidationError(
            "Le prix doit être un montant entier en FCFA."
        )
    return value


class CategorySerializer(serializers.ModelSerializer):
    # Champ modèle `CloudinaryField` (voir marketplace/models.py) : `ModelSerializer` ne sait
    # pas le mapper automatiquement, d'où la déclaration explicite. Lecture seule : l'icône
    # n'est éditable que via l'admin (`CategoryViewSet` est en lecture seule, voir
    # marketplace/views.py), donc pas besoin de valider un upload ici.
    icon = CloudinaryImageField(read_only=True, variant="thumbnail")

    class Meta:
        model = Category
        fields = "__all__"


class ListingImageSerializer(serializers.ModelSerializer):
    # Idem : upload géré explicitement dans `ListingViewSet._attach_uploaded_images` (voir
    # marketplace/views.py), pas via ce serializer — lecture seule ici.
    image = CloudinaryImageField(read_only=True, variant="card")

    class Meta:
        model = ListingImage
        fields = ["id", "image", "is_main"]


class ListingSerializer(serializers.ModelSerializer):
    images = ListingImageSerializer(many=True, read_only=True)
    seller_name = serializers.ReadOnlyField(source="seller.first_name")
    category_name = serializers.ReadOnlyField(source="category.name")
    company_name = serializers.ReadOnlyField(source="company.name")
    company_verified = serializers.ReadOnlyField(source="company.is_verified")
    is_favorited = serializers.SerializerMethodField()
    # Signal de confiance pour un vendeur PARTICULIER (les entreprises ont déjà
    # `company_verified`, mais rien n'existe côté `users.User` pour un particulier — pas de
    # KYC/vérification réelle). Plutôt qu'un faux badge "vérifié", on expose un compteur réel :
    # le nombre de commandes déjà menées à terme par ce vendeur, tous listings confondus.
    seller_completed_sales_count = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = [
            "id",
            "title",
            "description",
            "price",
            "quantity",
            "city",
            "category",
            "category_name",
            "seller",
            "seller_name",
            "seller_completed_sales_count",
            "company",
            "company_name",
            "company_verified",
            "status",
            "is_promoted",
            "images",
            "is_favorited",
            "created_at",
        ]
        read_only_fields = ["seller", "status", "is_promoted"]
        # Unités disponibles à la vente, hors commandes en cours. Fixées à la création, puis
        # modifiées uniquement par l'action `stock` (voir `update`).
        extra_kwargs = {"quantity": {"min_value": 1}}

    def update(self, instance, validated_data):
        # `quantity` ignorée : un formulaire renvoyé en entier remettrait en vente des unités
        # déjà commandées. Et seuls les champs reçus sont écrits, pour la même raison.
        validated_data.pop("quantity", None)
        for name, value in validated_data.items():
            setattr(instance, name, value)
        instance.save(update_fields=[*validated_data, "updated_at"])
        return instance

    def validate_price(self, value):
        return validate_price(value)

    def validate_company(self, value):
        # L'entreprise donne son nom et son badge vérifié à l'annonce (même faille que R-32).
        if value is not None and value.owner_id != self.context["request"].user.id:
            raise serializers.ValidationError("Cette entreprise n'est pas la vôtre.")
        return value

    def get_is_favorited(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return False
        return obj.favorited_by.filter(user=user).exists()

    def get_seller_completed_sales_count(self, obj):
        return Order.objects.filter(
            listing__seller_id=obj.seller_id, status="completed"
        ).count()


class StockChangeSerializer(serializers.Serializer):
    """Unités à ajouter (positif) ou à retirer (négatif) du stock disponible."""

    change = serializers.IntegerField(min_value=-1_000_000, max_value=1_000_000)


class OfferSerializer(serializers.ModelSerializer):
    listing_title = serializers.ReadOnlyField(source="listing.title")
    seller = serializers.ReadOnlyField(source="listing.seller_id")
    seller_name = serializers.ReadOnlyField(source="listing.seller.first_name")
    buyer_name = serializers.ReadOnlyField(source="buyer.first_name")

    class Meta:
        model = Offer
        fields = [
            "id",
            "listing",
            "listing_title",
            "buyer",
            "buyer_name",
            "seller",
            "seller_name",
            "proposed_price",
            "quantity",
            "status",
            "expires_at",
            "last_offered_by",
            "message",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "buyer",
            "status",
            "expires_at",
            "last_offered_by",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {"quantity": {"min_value": 1}}

    def validate_listing(self, value):
        if value.status != "active" or not value.seller.is_active:
            raise serializers.ValidationError("Cette annonce n'est plus disponible.")
        return value

    def validate_proposed_price(self, value):
        return validate_price(value)

    def validate(self, data):
        buyer = self.context["request"].user
        listing = data.get("listing") or (
            self.instance.listing if self.instance else None
        )
        if listing and listing.seller == buyer:
            raise serializers.ValidationError(
                "Vous ne pouvez pas négocier votre propre annonce."
            )
        if listing and data.get("quantity", 1) > listing.quantity:
            raise serializers.ValidationError(
                {"quantity": f"Il ne reste que {listing.quantity} exemplaire(s)."}
            )
        return data


class OfferCounterSerializer(serializers.Serializer):
    proposed_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, validators=[validate_price]
    )
