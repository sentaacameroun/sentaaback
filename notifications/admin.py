from django.contrib import admin

from common.admin import SentaaModelAdmin
from notifications.models import DeviceToken


@admin.register(DeviceToken)
class DeviceTokenAdmin(SentaaModelAdmin):
    list_display = (
        "user",
        "platform",
        "active",
        "device_id",
        "created_at",
        "updated_at",
    )
    list_filter = ("platform", "active")
    search_fields = ("user__phone_number", "user__email", "token", "device_id")
    readonly_fields = ("token", "created_at", "updated_at")
