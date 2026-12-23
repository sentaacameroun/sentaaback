from rest_framework.permissions import BasePermission


class IsPayoutAccountOwner(BasePermission):
    """Un compte de paiement n'est accessible qu'à son titulaire."""

    def has_object_permission(self, request, view, obj):
        return obj.user_id == request.user.pk
