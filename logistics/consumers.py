from channels.db import database_sync_to_async
from django.db.models import Q

from common.websocket import MemberConsumer
from logistics.models import Delivery


class DeliveryTrackingConsumer(MemberConsumer):
    async def connect(self):
        self.delivery_id = self.scope["url_route"]["kwargs"]["delivery_id"]
        user = self.scope["user"]

        if not user or not user.is_authenticated:
            await self.close(code=4001)
            return

        if not await self._can_view(user):
            await self.close(code=4003)
            return

        await self.accept_in_group(f"delivery_{self.delivery_id}")

    async def location_update(self, event):
        await self.send_json(event["location"])

    @database_sync_to_async
    def _can_view(self, user):
        return Delivery.objects.filter(
            Q(id=self.delivery_id)
            & (Q(courier=user) | Q(order__buyer=user) | Q(order__listing__seller=user))
        ).exists()


class CourierDispatchConsumer(MemberConsumer):
    async def connect(self):
        user = self.scope["user"]
        if not user or not user.is_authenticated or not user.is_courier:
            await self.close(code=4003)
            return

        await self.accept_in_group(f"courier_{user.id}")

    async def delivery_available(self, event):
        await self.send_json(event["delivery"])
