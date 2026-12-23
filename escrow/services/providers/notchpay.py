"""
Client NotchPay (Mobile Money Cameroun : MTN et Orange). Conforme au skill
`.claude/skills/notchpay-integration` (constats vérifiés en sandbox le 10 décembre 2026).

- Encaissement en **mode push uniquement** : on ne passe jamais par la page hébergée
  (`authorization_url`). Deux appels : `POST /payments` crée la transaction, puis
  `POST /payments/{trx}` déclenche l'invite sur le téléphone de l'acheteur.
- Authentification : la clé **publique** dans `Authorization` sur tout appel ; la clé
  **privée** dans `X-Grant`, exigée en plus pour `/transfers`.
"""

import logging

import requests
from django.conf import settings
from django.core.cache import cache

from .base import ChannelUnavailableError
from .base import DuplicateReferenceError
from .base import FLOW_USSD
from .base import is_definitive_refusal
from .base import parse_provider_amount
from .base import PaymentProviderClient
from .base import PaymentProviderError
from .base import PaymentRejectedError
from .base import ProviderResult
from .base import STATUS_FAILED
from .base import STATUS_PENDING
from .base import STATUS_SUCCESSFUL
from .base import to_xaf_units

logger = logging.getLogger(__name__)

_CHANNELS_CACHE_KEY = "notchpay:unavailable_payout_channels"
_CHANNELS_CACHE_SECONDS = 300

_SUCCESS_STATUSES = {"complete", "completed", "successful", "success"}
# `expired` : une invite restée sans réponse est un échec (skill, table des statuts).
_FAILURE_STATUSES = {"failed", "canceled", "cancelled", "rejected", "error", "expired"}

# Canaux internes (`PaymentTransaction.CHANNELS`) -> codes NotchPay. `cm.mobile` aiguille
# l'opérateur à l'encaissement mais il est refusé pour les retraits : on n'envoie donc
# toujours qu'un opérateur explicite.
_CHANNEL_CODES = {"mtn": "cm.mtn", "orange": "cm.orange"}


class NotchPayError(PaymentProviderError):
    """Raised when a call to the NotchPay API fails or times out."""


class NotchPayRejected(NotchPayError, PaymentRejectedError):
    """NotchPay refuse la demande (422) : numéro invalide ou d'un autre opérateur."""


class NotchPayDuplicateReference(NotchPayRejected, DuplicateReferenceError):
    """422 « The reference has already been taken » : le transfert existe déjà."""

    not_executed = False


class NotchPayChannelUnavailable(NotchPayRejected, ChannelUnavailableError):
    """422 « The selected channel is invalid » : retraits fermés chez cet opérateur."""


def _rejection(text):
    message = f"NotchPay a refusé la demande (422): {text}"
    lowered = (text or "").lower()
    if "reference" in lowered and "already" in lowered:
        return NotchPayDuplicateReference(message)
    if "selected channel is invalid" in lowered:
        return NotchPayChannelUnavailable(message)
    error = NotchPayRejected(message)
    error.recipient_refused = any(
        word in lowered for word in ("mobile money", "phone", "account_number")
    )
    return error


class NotchPayClient(PaymentProviderClient):
    name = "notchpay"
    supports_hosted_page = False

    def __init__(self):
        self.base_url = settings.NOTCHPAY_BASE_URL.rstrip("/")
        self.public_key = settings.NOTCHPAY_PUBLIC_KEY
        self.private_key = settings.NOTCHPAY_PRIVATE_KEY

    def _request(self, method, path, json=None, params=None, grant=False):
        url = f"{self.base_url}{path}"
        headers = {"Authorization": self.public_key}
        if grant:
            headers["X-Grant"] = self.private_key
        try:
            response = requests.request(
                method, url, json=json, params=params, headers=headers, timeout=15
            )
        except requests.RequestException as exc:
            raise NotchPayError(f"NotchPay request failed: {exc}") from exc

        if response.status_code == 422:
            raise _rejection(response.text)
        if not response.ok:
            error = NotchPayError(
                f"NotchPay error {response.status_code}: {response.text}"
            )
            error.not_executed = is_definitive_refusal(response.status_code)
            raise error
        try:
            return response.json()
        except ValueError as exc:
            # Demande acceptée mais réponse illisible : issue inconnue (`not_executed` faux).
            raise NotchPayError("NotchPay : réponse illisible") from exc

    @staticmethod
    def _channel_code(channel):
        try:
            return _CHANNEL_CODES[channel]
        except KeyError:
            error = NotchPayError(f"Canal NotchPay non supporté : {channel!r}")
            error.not_executed = True
            raise error from None

    @staticmethod
    def _normalize_status(raw_status):
        raw_status = (raw_status or "").lower()
        if raw_status in _SUCCESS_STATUSES:
            return STATUS_SUCCESSFUL
        if raw_status in _FAILURE_STATUSES:
            return STATUS_FAILED
        return STATUS_PENDING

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
    ):
        # Mode push uniquement : `return_url`/`cancel_url` sont ignorés (pas de page
        # hébergée). Un appel sans téléphone ou sans canal est un défaut d'appelant
        # (`InitiatePaymentSerializer` l'interdit déjà en amont), pas un paiement à tenter.
        if not phone or not channel:
            raise NotchPayError(
                "NotchPay : paiement par invite uniquement, phone et channel obligatoires"
            )
        channel_code = self._channel_code(channel)

        # 1. Création de la transaction. `reference` ne sert qu'une fois, pour toujours,
        # même après un échec : chaque tentative a la sienne (voir CollectService).
        created = self._request(
            "POST",
            "/payments",
            json={
                "amount": to_xaf_units(amount),
                "currency": currency,
                "reference": reference,
                "description": description,
                "customer": {"phone": phone},
            },
        )
        transaction = created.get("transaction") or {}
        trx = transaction.get("reference")
        if not trx:
            raise NotchPayError("NotchPay : réponse sans identifiant de transaction")

        # 2. Invite sur le téléphone. Se fait avec l'identifiant NotchPay (`trx.…`), pas
        # avec notre référence (404). Un numéro d'un autre opérateur est refusé en 422.
        try:
            charged = self._request(
                "POST",
                f"/payments/{trx}",
                json={"channel": channel_code, "data": {"phone": phone}},
            )
        except NotchPayRejected:
            # 422 : l'invite n'est pas partie, la saisie est à corriger. La transaction
            # reste `pending` chez NotchPay sans que personne puisse la payer.
            raise
        except NotchPayError as exc:
            # Timeout, 5xx, réponse illisible : on ne sait pas si l'invite est partie.
            # L'acheteur peut la valider, donc on rend `trx` à l'appelant pour qu'il le
            # conserve et que la réconciliation tranche (voir `CollectService.start`).
            exc.provider_reference = trx
            raise
        raw_status = (charged.get("transaction") or {}).get("status") or charged.get(
            "status"
        )
        return ProviderResult(
            provider_reference=trx,
            status=self._normalize_status(raw_status),
            payment_flow=FLOW_USSD,
            checkout_url=None,
            raw={"init": created, "charge": charged},
        )

    def verify_payment(self, provider_reference):
        result = self._request("GET", f"/payments/{provider_reference}")
        transaction = result.get("transaction") or {}
        # `transaction.amount` (entier, unité de la devise) et `transaction.currency`.
        return ProviderResult(
            provider_reference=transaction.get("reference", provider_reference),
            status=self._normalize_status(transaction.get("status")),
            raw=result,
            amount=parse_provider_amount(transaction.get("amount")),
            currency=transaction.get("currency"),
        )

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
    ):
        beneficiary = {"phone": account_number}
        if beneficiary_name:
            beneficiary["name"] = beneficiary_name
        payload = {
            "channel": self._channel_code(channel),
            "beneficiary": beneficiary,
            "amount": to_xaf_units(amount),
            "currency": currency,
            # Obligatoire côté NotchPay (422 sinon).
            "description": description or "Reversement",
        }
        if reference:
            # Une référence de transfert ne sert qu'une fois : renvoyer la même clé
            # d'idempotence après un appel dont on n'a pas vu la réponse est refusé (422)
            # au lieu de payer deux fois.
            payload["reference"] = reference
        try:
            result = self._request("POST", "/transfers", json=payload, grant=True)
        except NotchPayRejected as exc:
            if "insufficient" not in str(exc).lower():
                raise
            # Solde marchand insuffisant : rien n'est parti, et la même demande passera une
            # fois le compte approvisionné. Ce n'est pas un refus du bénéficiaire.
            logger.error(
                "NotchPay : solde marchand insuffisant, à approvisionner — tous les "
                "reversements sont concernés"
            )
            error = NotchPayError(str(exc))
            error.not_executed = True
            raise error from exc
        transfer = result.get("transfer") or result.get("transaction") or {}
        return ProviderResult(
            provider_reference=transfer.get("reference"),
            status=self._normalize_status(transfer.get("status")),
            raw=result,
        )

    def verify_transfer(self, provider_reference):
        result = self._request("GET", f"/transfers/{provider_reference}", grant=True)
        transfer = result.get("transfer") or result.get("transaction") or {}
        is_reversed = str(transfer.get("status") or "").lower() == "reversed"
        return ProviderResult(
            provider_reference=transfer.get("reference", provider_reference),
            status=(
                STATUS_FAILED
                if is_reversed
                else self._normalize_status(transfer.get("status"))
            ),
            needs_review=is_reversed,
            raw=result,
            amount=parse_provider_amount(transfer.get("amount")),
            currency=transfer.get("currency"),
            merchant_reference=transfer.get("merchant_reference"),
        )

    def unavailable_payout_channels(self):
        """
        Lit `GET /channels` (cache de quelques minutes). Un opérateur n'est écarté que si
        NotchPay annonce EXPLICITEMENT `payout = 0` : le format de la réponse varie selon la
        documentation, donc tout champ absent ou illisible vaut « disponible », et NotchPay
        tranche à l'envoi (`NotchPayChannelUnavailable`).
        """
        cached = cache.get(_CHANNELS_CACHE_KEY)
        if cached is not None:
            return set(cached)
        try:
            result = self._request("GET", "/channels", params={"country": "CM"})
        except NotchPayError:
            logger.warning("NotchPay : lecture de /channels impossible", exc_info=True)
            return set()
        unavailable = _closed_payout_channels(result)
        cache.set(_CHANNELS_CACHE_KEY, sorted(unavailable), _CHANNELS_CACHE_SECONDS)
        return unavailable


def _closed_payout_channels(result):
    entries = result
    if isinstance(result, dict):
        entries = next(
            (result[key] for key in ("items", "channels", "data") if result.get(key)),
            [],
        )
    if isinstance(entries, dict):
        entries = [
            {"id": code, **entry}
            for code, entry in entries.items()
            if isinstance(entry, dict)
        ]
    closed = set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        payout = entry.get("payout")
        if payout is None or str(payout).lower() not in ("0", "false"):
            continue
        values = {value for value in entry.values() if isinstance(value, str)}
        closed |= {name for name, code in _CHANNEL_CODES.items() if code in values}
    return closed
