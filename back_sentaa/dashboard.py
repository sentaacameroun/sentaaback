"""
Données du tableau de bord de l'admin (rendu par `templates/admin/index.html`).

Lecture seule. Chaque bloc n'est calculé que si l'utilisateur a le droit de consulter le
modèle concerné : un compte staff sans permission ne voit aucun chiffre.
"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import Count
from django.db.models import Q
from django.db.models import Sum
from django.db.models.functions import TruncDate
from django.urls import reverse
from django.utils import timezone

from back_sentaa.admin_ui import can_view
from back_sentaa.admin_ui import changelist_url
from back_sentaa.admin_ui import get_model_admin
from escrow.models import Dispute
from escrow.models import Order
from escrow.services.payouts import blocked_payouts
from escrow.services.payouts import held_payouts
from logistics.models import Delivery
from marketplace.models import Listing
from users.models import User

# Commandes payées par l'acheteur et pas encore clôturées.
IN_PROGRESS_STATUSES = ("paid_escrow", "shipped", "delivered")
# Fonds encaissés et ni reversés ni remboursés (litige, remboursement pas encore parti).
HELD_FUNDS_STATUSES = IN_PROGRESS_STATUSES + ("disputed", "refund_pending")

TREND_DAYS = 30
ACTIVITY_DAYS = 7
WEEKDAYS = ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim.")

DELIVERY_STATUS_TONES = {
    "pending_assignment": "warning",
    "assigned": "info",
    "picked_up": "info",
    "in_transit": "info",
    "delivered": "success",
    "failed": "danger",
    "cancelled": "danger",
}


def format_money(amount):
    """Montant en FCFA, à partir d'un `Decimal` uniquement (jamais de float)."""
    amount = amount or Decimal("0")
    decimals = 0 if amount == amount.to_integral_value() else 2
    text = f"{amount:,.{decimals}f}".replace(",", " ").replace(".", ",")
    return f"{text} FCFA"


def _percent(part, total):
    return round(100 * part / total) if total else 0


def _order_stats(now):
    since = now - timedelta(days=TREND_DAYS)
    return Order.objects.aggregate(
        total=Count("id"),
        completed=Count("id", filter=Q(status="completed")),
        in_progress=Count("id", filter=Q(status__in=IN_PROGRESS_STATUSES)),
        pending=Count("id", filter=Q(status="pending")),
        disputed=Count("id", filter=Q(status="disputed")),
        new_total=Count("id", filter=Q(created_at__gte=since)),
        new_completed=Count("id", filter=Q(status="completed", payout_at__gte=since)),
        held_count=Count("id", filter=Q(status__in=HELD_FUNDS_STATUSES)),
        held_amount=Sum("total_amount", filter=Q(status__in=HELD_FUNDS_STATUSES)),
    )


def _kpis(stats):
    trend = f"sur les {TREND_DAYS} derniers jours"
    return [
        {
            "title": "Commandes",
            "value": stats["total"],
            "delta": stats["new_total"],
            "note": trend,
            "url": changelist_url("escrow.Order"),
            "featured": True,
        },
        {
            "title": "Terminées",
            "value": stats["completed"],
            "delta": stats["new_completed"],
            "note": trend,
            "url": changelist_url("escrow.Order", "status__exact=completed"),
        },
        {
            "title": "En cours",
            "value": stats["in_progress"],
            "note": "Payées, pas encore clôturées",
            "url": changelist_url(
                "escrow.Order", f"status__in={','.join(IN_PROGRESS_STATUSES)}"
            ),
        },
        {
            "title": "En attente",
            "value": stats["pending"],
            "note": "En attente de paiement",
            "url": changelist_url("escrow.Order", "status__exact=pending"),
        },
    ]


def _activity(today):
    first_day = today - timedelta(days=ACTIVITY_DAYS - 1)
    counts = dict(
        Order.objects.filter(created_at__date__gte=first_day)
        .annotate(day=TruncDate("created_at"))
        .values_list("day")
        .annotate(total=Count("id"))
        .order_by()
    )
    days = [first_day + timedelta(days=offset) for offset in range(ACTIVITY_DAYS)]
    peak = max((counts.get(day, 0) for day in days), default=0)
    bars = []
    for day in days:
        count = counts.get(day, 0)
        if not count:
            tone, height = "empty", 30
        else:
            tone = "today" if day == today else "peak" if count == peak else "default"
            height = max(24, _percent(count, peak))
        bars.append(
            {
                "label": WEEKDAYS[day.weekday()],
                "date": day,
                "count": count,
                "tone": tone,
                "height": height,
            }
        )
    return {"bars": bars, "total": sum(bar["count"] for bar in bars)}


def _progress(stats):
    total = stats["total"]
    completed = _percent(stats["completed"], total)
    in_progress = _percent(stats["completed"] + stats["in_progress"], total)
    pending = _percent(
        stats["completed"] + stats["in_progress"] + stats["pending"], total
    )
    return {
        "percent": completed,
        # Longueurs cumulées des arcs de la jauge (sur 100).
        "completed_arc": completed,
        "in_progress_arc": in_progress,
        "pending_arc": pending,
        "other": total - stats["completed"] - stats["in_progress"] - stats["pending"],
    }


def _todo(request):
    """Éléments qui attendent une intervention humaine, par ordre d'urgence."""
    todo = []

    if can_view(request, "escrow.Payout"):
        stuck = blocked_payouts().count()
        if stuck:
            todo.append(
                {
                    "title": "Reversements bloqués",
                    "detail": "Échec définitif ou envoi sans confirmation.",
                    "count": stuck,
                    "url": changelist_url(
                        "escrow.Payout", "status__in=failed,submitted"
                    ),
                }
            )
        held = held_payouts().count()
        if held:
            todo.append(
                {
                    "title": "Reversements en attente",
                    "detail": "Compte de paiement manquant ou opérateur fermé.",
                    "count": held,
                    "url": changelist_url("escrow.Payout", "status__exact=requested"),
                }
            )

    if can_view(request, "escrow.Dispute"):
        disputed = Dispute.objects.filter(decision="").count()
        if disputed:
            todo.append(
                {
                    "title": "Commandes en litige",
                    "detail": "Les fonds restent bloqués jusqu'à résolution.",
                    "count": disputed,
                    "url": changelist_url("escrow.Dispute", "decision__isempty=1"),
                }
            )

    if can_view(request, "users.User"):
        applications = User.objects.filter(courier_application_status="pending").count()
        if applications:
            todo.append(
                {
                    "title": "Candidatures coursier",
                    "detail": "Pièces d'identité à vérifier.",
                    "count": applications,
                    "url": changelist_url(
                        "users.User", "courier_application_status__exact=pending"
                    ),
                }
            )

    return todo


def _latest_listings():
    return [
        {
            "title": listing.title,
            "city": listing.city,
            "price": format_money(listing.price),
            "created_at": listing.created_at,
            "url": reverse("admin:marketplace_listing_change", args=[listing.pk]),
        }
        for listing in Listing.objects.order_by("-created_at")[:5]
    ]


def _latest_deliveries():
    deliveries = []
    for delivery in Delivery.objects.select_related("courier").order_by("-created_at")[
        :4
    ]:
        courier = delivery.courier
        name = f"{courier.first_name} {courier.last_name}".strip() if courier else ""
        deliveries.append(
            {
                "courier": name or "Coursier non assigné",
                "initials": "".join(part[0] for part in name.split()[:2]).upper()
                or "?",
                "tracking_number": delivery.tracking_number,
                "status": delivery.get_status_display(),
                "tone": DELIVERY_STATUS_TONES.get(delivery.status, "info"),
                "url": reverse("admin:logistics_delivery_change", args=[delivery.pk]),
            }
        )
    return deliveries


def dashboard_callback(request, context):
    now = timezone.now()
    dashboard = {"todo": _todo(request)}

    if can_view(request, "escrow.Order"):
        stats = _order_stats(now)
        dashboard.update(
            kpis=_kpis(stats),
            activity=_activity(timezone.localdate(now)),
            progress=_progress(stats),
            held={
                "amount": format_money(stats["held_amount"]),
                "count": stats["held_count"],
                "url": changelist_url(
                    "escrow.Order", f"status__in={','.join(HELD_FUNDS_STATUSES)}"
                ),
            },
            orders_url=changelist_url("escrow.Order"),
        )

    if can_view(request, "marketplace.Listing"):
        dashboard.update(
            listings=_latest_listings(),
            listings_url=changelist_url("marketplace.Listing"),
        )
        if get_model_admin("marketplace.Listing").has_add_permission(request):
            dashboard["add_listing_url"] = reverse("admin:marketplace_listing_add")

    if can_view(request, "logistics.Delivery"):
        dashboard.update(
            deliveries=_latest_deliveries(),
            deliveries_url=changelist_url("logistics.Delivery"),
        )

    context["dashboard"] = dashboard
    return context
