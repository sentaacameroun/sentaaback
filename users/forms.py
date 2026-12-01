"""Formulaires de l'admin pour `users.User`, identifié par numéro de téléphone."""

from unfold.forms import UserChangeForm
from unfold.forms import UserCreationForm

from users.models import User


class SentaaUserCreationForm(UserCreationForm):
    class Meta:
        model = User
        fields = ("phone_number", "first_name", "last_name")


class SentaaUserChangeForm(UserChangeForm):
    class Meta:
        model = User
        fields = "__all__"
