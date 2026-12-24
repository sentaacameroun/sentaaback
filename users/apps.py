from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "users"

    def ready(self):
        from users import checks  # noqa: F401 — enregistre le check de l'email
        from users import signals  # noqa: F401 — enregistre les récepteurs post_delete
