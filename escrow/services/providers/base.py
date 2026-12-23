"""
Interface commune aux fournisseurs Mobile Money (NotchPay, KPay, ...).

Un seul fournisseur est actif à la fois, choisi via `settings.PAYMENT_PROVIDER`
(variable d'env `PAYMENT_PROVIDER`) et instancié par
`escrow.services.providers.get_payment_client`. Chaque client traduit les codes
propres à son fournisseur (statuts, erreurs) vers le vocabulaire normalisé défini
ici, afin que le reste du code (`escrow/views.py`, `escrow/tasks.py`,
`escrow/services/payouts.py`) n'ait jamais à connaître le fournisseur actif — voir
.claude/rules/escrow-core.md.
"""

from abc import ABC
from abc import abstractmethod
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal
from decimal import InvalidOperation


class PaymentProviderError(Exception):
    """Erreur générique de communication avec un fournisseur de paiement Mobile Money.

    Chaque client fournisseur (NotchPayError, KPayError, ...) sous-classe celle-ci, pour que
    les appelants puissent choisir de capturer soit l'erreur générique (chemin provider-
    agnostique : views/tasks/payouts), soit l'erreur spécifique (tests).

    `provider_reference` : référence fournisseur DÉJÀ créée au moment de l'échec, quand
    l'appel est ambigu (NotchPay : la transaction existe, mais l'appel qui déclenche
    l'invite a expiré ou échoué sans qu'on sache si elle est partie). L'appelant doit alors
    la conserver au lieu de libérer son créneau : l'acheteur peut valider l'invite et le
    paiement serait encaissé sans jamais être retrouvé.
    """

    provider_reference = None

    #: `True` seulement si l'on est CERTAIN que le fournisseur n'a rien exécuté (refus 4xx,
    #: erreur levée avant l'appel). Par défaut `False` : timeout, 5xx ou réponse illisible
    #: laissent un doute, et un reversement ne doit alors jamais être renvoyé
    #: automatiquement (risque de double virement, SPEC-02).
    not_executed = False


def is_definitive_refusal(status_code):
    """Un 4xx signifie que la demande n'a pas été exécutée. Exceptions : 408 (délai dépassé
    côté serveur) et 409 (référence déjà utilisée, donc une opération existe)."""
    return 400 <= status_code < 500 and status_code not in (408, 409)


class PaymentRejectedError(PaymentProviderError):
    """Le fournisseur refuse la demande à cause de ses données (HTTP 422) : numéro invalide
    ou n'appartenant pas à l'opérateur choisi. Ce n'est ni une panne ni un défaut de
    configuration : réessayer à l'identique ne sert à rien, l'utilisateur doit corriger sa
    saisie."""

    not_executed = True

    #: `True` si le refus porte sur le numéro ou l'opérateur du destinataire.
    recipient_refused = False


class DuplicateReferenceError(PaymentRejectedError):
    """La référence envoyée a déjà servi : une opération EXISTE chez le fournisseur, dont
    nous n'avons pas vu la réponse. À rattacher à la main, jamais à renvoyer."""

    not_executed = False


class ChannelUnavailableError(PaymentRejectedError):
    """L'opérateur n'accepte pas cette opération pour le moment (maintenance)."""


class InvalidAmountError(PaymentProviderError):
    """Montant non représentable en XAF (sous-unité non nulle). Sous-classe de
    `PaymentProviderError` pour que les appelants existants le traitent comme un échec
    d'appel (slot de collecte libéré, reversement en `failed`) plutôt qu'une erreur 500.
    """

    not_executed = True


def to_xaf_units(amount) -> int:
    """
    Seule conversion autorisée d'un montant Senta'a vers l'entier envoyé à un fournisseur
    (SPEC-03, R-28). Le XAF n'a pas de sous-unité : un montant avec des centimes est refusé,
    jamais tronqué (`int(Decimal("1030.50"))` envoyait 1030 et faisait perdre 0,50 XAF en
    silence). Les montants sont arrondis à l'entier dès la création de la commande
    (`escrow/serializers.py::OrderCreateSerializer`).
    """
    value = Decimal(str(amount))
    if value != value.to_integral_value():
        raise InvalidAmountError(f"Montant XAF non entier : {value}")
    return int(value)


def parse_provider_amount(raw):
    """Montant lu dans une réponse fournisseur, en `Decimal`, ou `None` s'il est absent,
    illisible ou non fini (`NaN`, `Infinity` : une comparaison avec `NaN` lève, et
    `Infinity` passerait pour un trop-perçu). L'appelant décide alors : voir
    `escrow/services/collect.py`."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


# Statuts normalisés, alignés sur `PaymentTransaction.STATUS_CHOICES` — seul vocabulaire que
# les appelants doivent connaître, quel que soit le fournisseur ayant traité l'opération.
STATUS_PENDING = "pending"
STATUS_SUCCESSFUL = "successful"
STATUS_FAILED = "failed"

# Façon dont l'acheteur complète une collecte, normalisée pour que le frontend n'ait jamais à
# deviner (ex. sur la seule présence/absence de `checkout_url`) — voir `ProviderResult` :
# - FLOW_REDIRECT : page hébergée fournisseur, `checkout_url` à ouvrir/rediriger.
# - FLOW_USSD : push direct sur le téléphone de l'acheteur, rien à afficher/ouvrir.
FLOW_REDIRECT = "redirect"
FLOW_USSD = "ussd"


@dataclass
class ProviderResult:
    """
    Résultat normalisé d'un appel fournisseur (initiation/vérification de paiement ou de
    transfert), indépendant du fournisseur l'ayant traité.

    - `provider_reference` : référence propre au fournisseur, à repasser tel quel à un futur
      appel `verify_payment`/`verify_transfer` (distincte de notre propre référence interne,
      stockée séparément par les appelants — voir `PaymentTransaction.external_ref`). Stockée
      dès la création (`PaymentTransaction.provider_reference`) pour que le webhook puisse la
      comparer à celle reçue dans son payload avant de faire confiance à `verify_payment` —
      voir `escrow/views.py::_CollectWebhookView._process`.
    - `status` : normalisé (STATUS_PENDING / STATUS_SUCCESSFUL / STATUS_FAILED).
    - `payment_flow` : uniquement pertinent pour `initialize_payment` — FLOW_REDIRECT (page
      hébergée fournisseur, `checkout_url` à ouvrir) ou FLOW_USSD (push direct, rien à
      afficher). Le frontend doit se fier à CE champ, jamais deviner à partir de la présence
      ou non de `checkout_url` — plusieurs fournisseurs, plusieurs modes.
    - `checkout_url` : rempli uniquement si `payment_flow == FLOW_REDIRECT`.
    - `raw` : réponse brute du fournisseur, conservée pour l'audit
      (`PaymentTransaction.raw_response`) — **jamais renvoyée telle quelle au client** (elle
      peut contenir des identifiants internes du fournisseur sans utilité pour le frontend).
      Seuls `reference`/`status`/`payment_flow`/`checkout_url` sont utiles au frontend — voir
      `escrow/views.py::initiate_payment`.
    - `amount` / `currency` : montant réellement encaissé selon le fournisseur (`Decimal`) et
      sa devise, renseignés par `verify_payment`. Comparés au montant attendu avant tout
      crédit (`escrow/services/collect.py`, SPEC-03 R-27). `None` si le fournisseur ne les a
      pas renvoyés.
    - `merchant_reference` : NOTRE référence telle que relue chez le fournisseur, renseignée
      par `verify_transfer`. Sert à contrôler un transfert rattaché à la main.
    - `needs_review` : issue qu'un humain doit contrôler avant toute relance (NotchPay :
      transfert `reversed`, l'argent est revenu après coup).
    """

    provider_reference: str | None
    status: str
    payment_flow: str = FLOW_USSD
    checkout_url: str | None = None
    raw: dict = field(default_factory=dict)
    amount: Decimal | None = None
    currency: str | None = None
    merchant_reference: str | None = None
    needs_review: bool = False


class PaymentProviderClient(ABC):
    """Un client par fournisseur. Voir `escrow/services/providers/notchpay.py` et
    `escrow/services/providers/kpay.py` pour les implémentations concrètes."""

    #: `True` si le fournisseur sait proposer une page hébergée (aucun `phone`/`channel`).
    #: `False` : paiement par invite sur le téléphone uniquement (NotchPay, mode push).
    supports_hosted_page = False

    #: Identifiant court du fournisseur — doit correspondre à une valeur de
    #: `PaymentTransaction.PROVIDERS` (stocké sur chaque transaction pour la traçabilité et
    #: pour que la réconciliation interroge le bon fournisseur — voir escrow/tasks.py).
    name: str

    @abstractmethod
    def initialize_payment(
        self,
        *,
        amount,
        phone,
        currency,
        reference,
        channel=None,
        description="",
        metadata=None,
        return_url=None,
        cancel_url=None,
    ) -> ProviderResult:
        """Initie une collecte (paiement acheteur). `reference` est NOTRE référence interne
        (idempotence côté Senta'a) ; certains fournisseurs (KPay) l'exigent aussi côté
        fournisseur (`externalId`) pour leur propre idempotence — défense en profondeur.

        `channel` fourni → paiement direct (KPay : push USSD). `channel` absent → mode page
        hébergée explicite (KPay : mode GATEWAY, nécessite alors `return_url` — fournie par
        le frontend, voir `escrow/serializers.py::InitiatePaymentSerializer`) ; les
        fournisseurs sans page hébergée (`supports_hosted_page = False`, NotchPay : push
        uniquement) exigent `phone` et `channel` et ignorent `return_url`/`cancel_url`.
        """

    @abstractmethod
    def verify_payment(self, provider_reference) -> ProviderResult:
        """Statut à jour d'une collecte, via la référence FOURNISSEUR (pas la nôtre)."""

    @abstractmethod
    def initialize_transfer(
        self,
        *,
        amount,
        account_number,
        channel,
        currency,
        reference=None,
        description="",
        beneficiary_name=None,
    ) -> ProviderResult:
        """Initie un reversement (vendeur ou coursier). `beneficiary_name` : nom du
        titulaire du compte, transmis aux fournisseurs qui l'acceptent (NotchPay)."""

    @abstractmethod
    def verify_transfer(self, provider_reference) -> ProviderResult:
        """Statut à jour d'un reversement, via la référence FOURNISSEUR."""

    def unavailable_payout_channels(self) -> set[str]:
        """Opérateurs dont le fournisseur annonce les retraits fermés (`mtn`/`orange`). Vide
        si l'information n'existe pas ou n'est pas lisible : le fournisseur tranchera.
        """
        return set()
