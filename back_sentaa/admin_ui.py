"""
Configuration de l'habillage de l'admin (django-unfold) : thème et navigation latérale.

La navigation est construite à chaque requête et ne contient que les écrans que
l'utilisateur a le droit de consulter. Le tableau de bord est dans `dashboard.py`.
"""

from django.apps import apps
from django.contrib import admin
from django.templatetags.static import static
from django.urls import reverse

# (titre du groupe, repliable, [(libellé, icône Material Symbols, modèle)])
SIDEBAR_GROUPS = (
    (
        "Menu",
        False,
        [
            ("Commandes", "shopping_bag", "escrow.Order"),
            ("Transactions", "account_balance_wallet", "escrow.PaymentTransaction"),
            ("Reversements", "payments", "escrow.Payout"),
            ("Litiges", "gavel", "escrow.Dispute"),
            ("Livraisons", "local_shipping", "logistics.Delivery"),
            ("Annonces", "storefront", "marketplace.Listing"),
            ("Offres d'emploi", "work", "jobs.JobOffer"),
            ("Candidatures", "description", "jobs.JobApplication"),
            ("Utilisateurs", "group", "users.User"),
            ("Comptes de paiement", "account_balance", "users.PayoutAccount"),
            ("Entreprises", "apartment", "companies.CompanyProfile"),
        ],
    ),
    (
        "Catalogue",
        True,
        [
            ("Catégories", "category", "marketplace.Category"),
            ("Offres de prix", "sell", "marketplace.Offer"),
            ("Annonces favorites", "favorite", "marketplace.ListingFavorite"),
            ("Emplois favoris", "bookmark", "jobs.JobOfferFavorite"),
        ],
    ),
    (
        "Communication",
        True,
        [
            ("Conversations", "forum", "chat.Conversation"),
            ("Messages", "chat", "chat.Message"),
            ("Appareils (push)", "smartphone", "notifications.DeviceToken"),
        ],
    ),
    (
        "Sécurité",
        True,
        [
            ("Groupes", "shield", "auth.Group"),
            ("Jetons émis", "key", "token_blacklist.OutstandingToken"),
            ("Jetons révoqués", "block", "token_blacklist.BlacklistedToken"),
            ("Tentatives de connexion", "lock_clock", "axes.AccessAttempt"),
            ("Journal des accès", "history", "axes.AccessLog"),
            ("Échecs de connexion", "gpp_bad", "axes.AccessFailureLog"),
        ],
    ),
)


def get_model_admin(model_label):
    return admin.site._registry.get(apps.get_model(model_label))


def can_view(request, model_label):
    model_admin = get_model_admin(model_label)
    return model_admin is not None and model_admin.has_view_permission(request)


def changelist_url(model_label, query=""):
    meta = apps.get_model(model_label)._meta
    url = reverse(f"admin:{meta.app_label}_{meta.model_name}_changelist")
    return f"{url}?{query}" if query else url


def _badge_count(model_label):
    """Nombre d'éléments en attente d'une action humaine, affiché à côté du menu."""
    if model_label == "escrow.Dispute":
        return apps.get_model(model_label).objects.filter(decision="").count()
    if model_label == "users.User":
        return (
            apps.get_model(model_label)
            .objects.filter(courier_application_status="pending")
            .count()
        )
    return 0


def navigation(request):
    groups = [
        {
            "title": None,
            "items": [
                {
                    "title": "Tableau de bord",
                    "icon": "dashboard",
                    "link": reverse("admin:index"),
                }
            ],
        }
    ]
    for title, collapsible, entries in SIDEBAR_GROUPS:
        items = []
        for label, icon, model_label in entries:
            if not can_view(request, model_label):
                continue
            item = {
                "title": label,
                "icon": icon,
                "link": changelist_url(model_label),
            }
            count = _badge_count(model_label)
            if count:
                item.update(badge=str(count), badge_variant="primary")
            items.append(item)
        if items:
            groups.append({"title": title, "collapsible": collapsible, "items": items})
    return groups


UNFOLD = {
    "SITE_TITLE": "Senta'a Admin",
    "SITE_HEADER": "Senta'a",
    "SITE_ICON": lambda request: static("img/sentaa-logo.png"),
    "SITE_URL": None,
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": False,
    # Pas de clé "THEME" : elle forcerait un thème et masquerait le sélecteur
    # Clair / Sombre / Système (réglage par défaut : celui du système).
    "BORDER_RADIUS": "12px",
    "STYLES": [lambda request: static("css/sentaa_admin.css")],
    "SCRIPTS": [lambda request: static("js/sentaa_views.js")],
    "DASHBOARD_CALLBACK": "back_sentaa.dashboard.dashboard_callback",
    "COLORS": {
        # Neutres légèrement verdis, utilisés notamment par le mode sombre.
        "base": {
            "50": "#f8faf9",
            "100": "#f1f4f2",
            "200": "#e4e9e6",
            "300": "#cfd6d2",
            "400": "#9aa5a0",
            "500": "#6b7671",
            "600": "#4d5752",
            "700": "#333d38",
            "800": "#232e28",
            "900": "#121a16",
            "950": "#0a100d",
        },
        "primary": {
            "50": "#eef8f2",
            "100": "#d6eee0",
            "200": "#afddc3",
            "300": "#7cc6a0",
            "400": "#4aa87b",
            "500": "#2b8c5f",
            "600": "#1f7a4f",
            "700": "#196241",
            "800": "#164e35",
            "900": "#12402c",
            "950": "#08241a",
        },
    },
    "SIDEBAR": {
        "show_search": False,
        "show_all_applications": False,
        "navigation": "back_sentaa.admin_ui.navigation",
    },
    "COMMAND": {
        "search_models": [
            "users.user",
            "marketplace.listing",
            "logistics.delivery",
            "companies.companyprofile",
        ],
    },
}
