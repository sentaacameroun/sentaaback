"""
Base commune des `ModelAdmin` du projet, habillés par django-unfold.

Tout nouvel admin doit hériter de `SentaaModelAdmin` (et non de `django.contrib.admin`),
sinon ses champs et listes s'affichent sans style.
"""

import django
from phonenumber_field.modelfields import PhoneNumberField
from unfold.admin import ModelAdmin
from unfold.templatetags import unfold as unfold_tags
from unfold.widgets import UnfoldAdminTextInputWidget


def _flatten_context(context):
    """`Context.flatten()` tolérant aux contextes imbriqués créés par `context.new()`."""
    keys = {
        key for layer in context.dicts if hasattr(layer, "keys") for key in layer.keys()
    }
    return {key: context[key] for key in keys}


# Django 5.0 plante sur `flatten()` dans ce cas (ticket #35417, corrigé en 5.1) alors que
# django-unfold ne le contourne que pour Django 4.2 : formulaires et listes de l'admin
# renverraient une erreur 500. À supprimer lors du passage à Django 5.2.
if django.VERSION < (5, 1):
    unfold_tags._flatten_context = _flatten_context


class SentaaModelAdmin(ModelAdmin):
    # Unfold ne connaît pas ce type de champ tiers : widget stylé explicitement.
    formfield_overrides = {PhoneNumberField: {"widget": UnfoldAdminTextInputWidget}}
    list_filter_sheet = True


class SuperuserOnlyMixin:
    """Écran réservé aux superutilisateurs, même si un staff en a reçu les permissions."""

    def has_module_permission(self, request):
        return request.user.is_superuser and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_delete_permission(request, obj)


class SaveChangedFieldsOnlyMixin:
    """N'écrit que les champs modifiés dans le formulaire.

    Un `save()` complet réécrirait aussi les champs en lecture seule avec la valeur lue au
    début de la requête, annulant un changement de statut survenu entre-temps (coursier,
    webhook, réconciliation).
    """

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        fields = list(form.changed_data)
        if fields:
            fields += [
                f.name for f in obj._meta.fields if getattr(f, "auto_now", False)
            ]
        obj.save(update_fields=fields)


def short_ref(pk):
    """Référence courte et lisible pour les objets identifiés par UUID."""
    return f"#{str(pk)[:8].upper()}"
