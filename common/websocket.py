from channels.generic.websocket import AsyncJsonWebsocketConsumer


def member_group(user_id):
    """Groupe de toutes les connexions ouvertes d'un membre."""
    return f"user_{user_id}"


class MemberConsumer(AsyncJsonWebsocketConsumer):
    """Connexion d'un membre à un groupe, coupée si son compte est désactivé."""

    joined_groups = ()

    async def accept_in_group(self, group_name):
        self.group_name = group_name
        self.joined_groups = (group_name, member_group(self.scope["user"].pk))
        for group in self.joined_groups:
            await self.channel_layer.group_add(group, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        for group in self.joined_groups:
            await self.channel_layer.group_discard(group, self.channel_name)

    async def session_closed(self, event):
        # Envoyé par users/services/sessions.py.
        await self.close(code=4001)
