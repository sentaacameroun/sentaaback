"""
Architecture multi-provider Mobile Money. Un seul fournisseur est actif à la fois, choisi via
la variable d'env `PAYMENT_PROVIDER` (`settings.PAYMENT_PROVIDER`) et instancié par
`get_payment_client()` — jamais en instanciant `NotchPayClient()`/`KPayClient()` directement
dans `escrow/views.py`, `escrow/tasks.py` ou `escrow/services/payouts.py` (sauf dans les
webhooks, qui sont par construction propres à UN fournisseur : voir `escrow/views.py`).

Ajouter un fournisseur : créer `<nom>.py` implémentant `PaymentProviderClient` (voir
`.base`), puis l'enregistrer dans `_PROVIDERS` ci-dessous et dans
`PaymentTransaction.PROVIDERS` (escrow/models.py).

Désactiver un fournisseur sans supprimer son code : KPay est éteint par défaut
(`settings.KPAY_ENABLED`, décembre 2026, tarifs trop élevés). Un fournisseur désactivé ne peut
plus ouvrir de nouvelle opération (collecte, reversement) ni recevoir de webhook, mais reste
interrogeable pour faire converger les transactions déjà ouvertes chez lui (réconciliation).
"""

from django.conf import settings

from .base import ChannelUnavailableError
from .base import DuplicateReferenceError
from .base import FLOW_REDIRECT
from .base import FLOW_USSD
from .base import InvalidAmountError
from .base import PaymentProviderClient
from .base import PaymentProviderError
from .base import PaymentRejectedError
from .base import ProviderResult
from .base import STATUS_FAILED
from .base import STATUS_PENDING
from .base import STATUS_SUCCESSFUL
from .base import to_xaf_units
from .kpay import KPayClient
from .kpay import KPayError
from .notchpay import NotchPayClient
from .notchpay import NotchPayError

_PROVIDERS = {
    "notchpay": NotchPayClient,
    "kpay": KPayClient,
}


def is_provider_enabled(name):
    """NotchPay est toujours disponible ; KPay seulement si `KPAY_ENABLED`."""
    if name == "kpay":
        return bool(getattr(settings, "KPAY_ENABLED", False))
    return name in _PROVIDERS


def active_provider_supports_hosted_page():
    """Le fournisseur actif propose-t-il une page hébergée ? Sinon, `phone_number` et
    `channel` sont obligatoires pour payer (voir `InitiatePaymentSerializer`)."""
    provider_cls = _PROVIDERS.get(settings.PAYMENT_PROVIDER)
    return bool(provider_cls and provider_cls.supports_hosted_page)


def get_payment_client(provider_name=None):
    """
    Fabrique du client de paiement. Sans argument, lit `settings.PAYMENT_PROVIDER`
    (fournisseur actif pour toute NOUVELLE opération), qui doit être activé : un fournisseur
    désactivé lève `PaymentProviderError` (le check `escrow.E001` refuse déjà cette
    configuration au démarrage, voir escrow/checks.py).

    `provider_name` explicite sert à la réconciliation (escrow/tasks.py) et à la reprise
    d'une collecte périmée : chaque `PaymentTransaction` garde le fournisseur qui l'a
    réellement traitée (`PaymentTransaction.provider`), pour qu'un changement de
    `PAYMENT_PROVIDER` en cours de route n'envoie jamais une réconciliation vers le mauvais
    fournisseur. Ce chemin reste ouvert même si ce fournisseur est désactivé depuis :
    l'argent déjà engagé chez lui doit pouvoir converger. Une valeur vide (lignes créées
    avant l'ajout du champ, voir escrow/models.py) retombe sur le fournisseur actif.
    """
    name = provider_name or settings.PAYMENT_PROVIDER
    try:
        provider_cls = _PROVIDERS[name]
    except KeyError:
        error = PaymentProviderError(
            f"PAYMENT_PROVIDER={name!r} inconnu (valeurs valides : "
            f"{', '.join(sorted(_PROVIDERS))})"
        )
        error.not_executed = True
        raise error from None
    if not provider_name and not is_provider_enabled(name):
        error = PaymentProviderError(
            f"Le fournisseur {name!r} est désactivé (voir KPAY_ENABLED) ; aucune nouvelle "
            "opération ne peut être ouverte chez lui"
        )
        error.not_executed = True
        raise error
    return provider_cls()


__all__ = [
    "ChannelUnavailableError",
    "DuplicateReferenceError",
    "InvalidAmountError",
    "PaymentProviderClient",
    "PaymentProviderError",
    "PaymentRejectedError",
    "ProviderResult",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_SUCCESSFUL",
    "FLOW_REDIRECT",
    "FLOW_USSD",
    "KPayClient",
    "KPayError",
    "NotchPayClient",
    "NotchPayError",
    "get_payment_client",
    "active_provider_supports_hosted_page",
    "is_provider_enabled",
    "to_xaf_units",
]
