from django.urls import include
from django.urls import path
from rest_framework.routers import DefaultRouter

from chat.views import ConversationViewSet
from chat.views import WebSocketTicketView

router = DefaultRouter()
router.register(r"conversations", ConversationViewSet, basename="conversation")

urlpatterns = [
    path("chat/", include(router.urls)),
    path("ws-ticket/", WebSocketTicketView.as_view(), name="ws-ticket"),
]
