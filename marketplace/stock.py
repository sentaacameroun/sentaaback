"""
Stock d'une annonce (SPEC-01) : seul endroit qui modifie `Listing.quantity` et le statut qui
en découle. Chaque fonction s'appelle dans la transaction de l'appelant et verrouille la
ligne de l'annonce. Ordre des verrous dans tout le projet : commande, puis livraison, puis
annonce.
"""

from django.db.models import ProtectedError

from marketplace.models import Listing


class OutOfStock(Exception):
    """L'annonce n'est plus en vente, ou il ne reste pas assez d'unités."""

    def __init__(self, available):
        self.available = available
        super().__init__(f"{available} unité(s) disponible(s)")


def lock_listing(listing_id):
    # `no_key` : ne bloque pas l'ajout d'une ligne qui référence l'annonce (photo en cours
    # d'envoi, offre), et n'est pas bloqué par lui.
    return Listing.objects.select_for_update(no_key=True).get(pk=listing_id)


def take_units(listing, quantity):
    """Retire `quantity` unités d'une annonce déjà verrouillée (`lock_listing`)."""
    on_sale = listing.status == "active" and listing.seller.is_active
    available = listing.quantity if on_sale else 0
    if quantity > available:
        raise OutOfStock(available)
    listing.quantity -= quantity
    if listing.quantity == 0:
        # La commande qui vient de tout prendre n'est pas encore payée.
        listing.status = "reserved"
    listing.save(update_fields=["quantity", "status", "updated_at"])


def adjust_units(listing_id, change):
    """Le vendeur ajoute (ou retire) des unités disponibles. Une variation, jamais une valeur
    absolue : il a pu en vendre depuis l'affichage de son écran."""
    listing = lock_listing(listing_id)
    if listing.quantity + change < 0:
        raise OutOfStock(listing.quantity)
    listing.quantity += change
    listing.save(update_fields=["quantity", "updated_at"])
    refresh_status(listing)
    return listing


def return_units(listing_id, quantity):
    """Remet en vente les unités d'une commande qui n'a pas abouti."""
    listing = lock_listing(listing_id)
    listing.quantity += quantity
    listing.save(update_fields=["quantity", "updated_at"])
    refresh_status(listing)


def archive(listing_id):
    """Retire l'annonce de la vente. Ses commandes en cours continuent normalement."""
    listing = lock_listing(listing_id)
    if listing.status != "archived":
        listing.status = "archived"
        listing.save(update_fields=["status", "updated_at"])
    return listing


def delete_or_archive(listing_id):
    """Supprime l'annonce, ou l'archive si une commande y fait référence : l'historique
    financier doit toujours pouvoir retrouver ce qui a été vendu (SPEC-04, R-39)."""
    # Verrou complet : ni commande ni offre ne peut s'ajouter pendant la suppression.
    listing = Listing.objects.select_for_update().get(pk=listing_id)
    try:
        listing.delete()
    except ProtectedError:
        archive(listing_id)


def refresh_status(listing):
    """Aligne le statut d'une annonce verrouillée sur son stock. Une annonce archivée par
    son vendeur (ou par le staff) le reste."""
    if listing.status == "archived":
        return
    if listing.quantity > 0:
        status = "active"
    elif listing.orders.filter(status="pending", holds_stock=True).exists():
        status = "reserved"
    else:
        status = "sold"
    if listing.status != status:
        listing.status = status
        listing.save(update_fields=["status", "updated_at"])
