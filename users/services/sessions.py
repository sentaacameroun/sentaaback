from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from common.websocket import member_group
from notifications.models import DeviceToken


def close_sessions(user_id):
    """
    Ferme tout ce qu'un membre désactivé a d'ouvert : jetons de rafraîchissement,
    notifications et WebSockets. Les jetons d'un compte inactif sont déjà refusés ; les
    révoquer évite qu'ils ne resservent s'il redevient actif.
    """
    with transaction.atomic():
        tokens = OutstandingToken.objects.filter(
            user_id=user_id,
            expires_at__gt=timezone.now(),
            blacklistedtoken__isnull=True,
        )
        BlacklistedToken.objects.bulk_create(
            [BlacklistedToken(token=token) for token in tokens], ignore_conflicts=True
        )
        DeviceToken.objects.filter(user_id=user_id, active=True).update(active=False)
        transaction.on_commit(
            lambda: async_to_sync(get_channel_layer().group_send)(
                member_group(user_id), {"type": "session.closed"}
            ),
            robust=True,
        )
