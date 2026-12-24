from drf_spectacular.utils import extend_schema
from drf_spectacular.utils import inline_serializer
from rest_framework import mixins
from rest_framework import permissions
from rest_framework import serializers
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from chat.models import Conversation
from chat.permissions import IsConversationParticipant
from chat.serializers import ConversationCreateSerializer
from chat.serializers import ConversationSerializer
from chat.serializers import MessageSerializer
from chat.tickets import issue_ticket
from chat.tickets import TTL_SECONDS


class WebSocketTicketView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    # Un ticket par (re)connexion : ne consomme pas le quota général du membre.
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "ws_ticket"

    @extend_schema(
        summary="Ticket pour ouvrir un WebSocket (`/ws/...?ticket=`)",
        description="Valable 30 secondes, pour une seule connexion.",
        request=None,
        responses=inline_serializer(
            "WebSocketTicket",
            {
                "ticket": serializers.CharField(),
                "expires_in": serializers.IntegerField(),
            },
        ),
        tags=["Temps réel"],
    )
    def post(self, request):
        return Response(
            {"ticket": issue_ticket(request.user), "expires_in": TTL_SECONDS}
        )


class ConversationViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = ConversationSerializer

    def get_queryset(self):
        return (
            Conversation.objects.filter(participants=self.request.user)
            .select_related("listing")
            .prefetch_related("participants")
            .distinct()
        )

    def get_permissions(self):
        if self.action in ("retrieve", "messages"):
            return [permissions.IsAuthenticated(), IsConversationParticipant()]
        return [permissions.IsAuthenticated()]

    def create(self, request, *args, **kwargs):
        serializer = ConversationCreateSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        buyer = request.user

        listing = serializer.validated_data.get("listing")
        order = serializer.validated_data.get("order")
        if order:
            listing = order.listing
            other = order.buyer if order.buyer != buyer else order.listing.seller
        else:
            other = listing.seller

        if other == buyer:
            return Response(
                {"error": "Impossible de créer une conversation avec vous-même."},
                status=400,
            )

        conversation, _ = Conversation.get_or_create_for_listing(buyer, other, listing)
        if order and conversation.order_id != order.id:
            conversation.order = order
            conversation.save(update_fields=["order"])

        return Response(
            ConversationSerializer(conversation, context={"request": request}).data,
            status=201,
        )

    @action(detail=True, methods=["get"])
    def messages(self, request, pk=None):
        conversation = self.get_object()
        queryset = conversation.messages.select_related("sender").order_by("created_at")
        page = self.paginate_queryset(queryset)
        serializer = MessageSerializer(
            page if page is not None else queryset, many=True
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)
