from django.db.models import Q
from rest_framework import serializers

from chat.models import Conversation
from chat.models import Message
from escrow.models import Order
from marketplace.models import Listing


class MessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Message
        fields = ["id", "conversation", "sender", "body", "is_read", "created_at"]
        read_only_fields = ["id", "conversation", "sender", "is_read", "created_at"]


class ConversationSerializer(serializers.ModelSerializer):
    last_message = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()
    other_participant = serializers.SerializerMethodField()
    other_participant_name = serializers.SerializerMethodField()
    listing_title = serializers.ReadOnlyField(source="listing.title")

    class Meta:
        model = Conversation
        fields = [
            "id",
            "participants",
            "other_participant",
            "other_participant_name",
            "listing",
            "listing_title",
            "order",
            "created_at",
            "last_message",
            "unread_count",
        ]
        read_only_fields = fields

    def get_last_message(self, obj):
        message = obj.messages.order_by("-created_at").first()
        return MessageSerializer(message).data if message else None

    def get_unread_count(self, obj):
        user = self.context["request"].user
        return obj.messages.filter(is_read=False).exclude(sender=user).count()

    def _other_participant(self, obj):
        user = self.context["request"].user
        return next((p for p in obj.participants.all() if p.id != user.id), None)

    def get_other_participant(self, obj):
        other = self._other_participant(obj)
        return str(other.id) if other else None

    def get_other_participant_name(self, obj):
        other = self._other_participant(obj)
        return other.first_name if other else None


class ContactableListingField(serializers.PrimaryKeyRelatedField):
    """Annonce en vente, ou déjà liée à l'utilisateur par une commande ou une conversation."""

    def get_queryset(self):
        user = self.context["request"].user
        return Listing.objects.filter(
            Q(status="active")
            | Q(pk__in=Order.objects.filter(buyer=user).values("listing"))
            | Q(pk__in=Conversation.objects.filter(participants=user).values("listing"))
        )


class OwnOrderField(serializers.PrimaryKeyRelatedField):
    """Commande dont l'utilisateur est l'acheteur ou le vendeur (SPEC-04, R-35)."""

    def get_queryset(self):
        user = self.context["request"].user
        return Order.objects.filter(Q(buyer=user) | Q(listing__seller=user))


class ConversationCreateSerializer(serializers.Serializer):
    listing = ContactableListingField(required=False)
    order = OwnOrderField(required=False)

    def validate(self, data):
        if not data.get("listing") and not data.get("order"):
            raise serializers.ValidationError("Fournir 'listing' ou 'order'.")
        return data
