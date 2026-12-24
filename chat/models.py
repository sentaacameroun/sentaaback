import uuid

from django.conf import settings
from django.db import models
from django.db import transaction

from marketplace.stock import lock_listing


class Conversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    participants = models.ManyToManyField(
        settings.AUTH_USER_MODEL, related_name="conversations"
    )
    listing = models.ForeignKey(
        "marketplace.Listing",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="conversations",
    )
    order = models.ForeignKey(
        "escrow.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="conversations",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    @classmethod
    def get_or_create_for_listing(cls, buyer, seller, listing):
        existing = cls.objects.filter(listing=listing, participants=buyer).filter(
            participants=seller
        )
        conversation = existing.first()
        if conversation:
            return conversation, False
        with transaction.atomic():
            # L'annonce sert de verrou (SPEC-04, R-36) : de deux ouvertures simultanées, la
            # seconde attend, puis retrouve la conversation créée par la première.
            lock_listing(listing.pk)
            conversation = existing.first()
            if conversation:
                return conversation, False
            conversation = cls.objects.create(listing=listing)
            conversation.participants.set([buyer, seller])
        return conversation, True

    def __str__(self):
        return f"Conversation {self.id}"


class Message(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="messages"
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_messages"
    )
    body = models.TextField()
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.sender_id}: {self.body[:30]}"
