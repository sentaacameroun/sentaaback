"""Tickets de connexion WebSocket (SPEC-05, R-53).

Un navigateur ne peut pas envoyer d'en-tête `Authorization` sur un WebSocket : l'accès passe
dans l'URL, donc dans des journaux. Un ticket ne sert qu'une fois et vaut 30 secondes, là où
un jeton de session ouvrirait toute l'API pendant 30 minutes.
"""

import secrets

from django.core.cache import cache

TTL_SECONDS = 30


def _key(ticket):
    return f"ws_ticket:{ticket}"


def issue_ticket(user):
    ticket = secrets.token_urlsafe(32)
    cache.set(_key(ticket), str(user.pk), timeout=TTL_SECONDS)
    return ticket


def redeem_ticket(ticket):
    """Consomme le ticket et renvoie l'identifiant du membre, ou `None`."""
    user_id = cache.get(_key(ticket))
    # `delete` ne renvoie True qu'une fois : usage unique, même en simultané.
    if user_id is None or not cache.delete(_key(ticket)):
        return None
    return user_id
