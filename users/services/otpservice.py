"""Codes à usage unique : envoi, vérification et limites (SPEC-05, R-47 et R-48).

Les limites portent sur le destinataire (email ou numéro), pas sur l'adresse IP : derrière le
NAT d'un opérateur mobile, une même adresse sert à des milliers de personnes, alors qu'un
attaquant en change facilement.
"""

import logging
import secrets

from django.conf import settings
from django.core.cache import cache
from django.utils.crypto import constant_time_compare
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import Throttled

from users.services.emailservice import EmailDeliveryError
from users.services.emailservice import OTPEmailService
from users.services.smsservice import SMSDeliveryError
from users.services.smsservice import TwilioSMSService

logger = logging.getLogger(__name__)

CODE_TTL_SECONDS = 300
DAY_SECONDS = 24 * 3600


class OTPSendError(Exception):
    """Raised when the OTP was generated but could not be delivered to the user."""


class OTPLimited(Throttled):
    """Trop d'envois ou d'essais pour ce destinataire : 429 avec `Retry-After`."""

    default_detail = "Trop de tentatives."


def _increment(key, ttl):
    """Compteur à fenêtre fixe : `ttl` part du premier appel et n'est pas prolongé."""
    cache.add(key, 0, ttl)
    try:
        return cache.incr(key)
    except ValueError:  # expiré entre les deux appels
        cache.set(key, 1, ttl)
        return 1


class OTPService:
    @staticmethod
    def _key(kind, identifier, purpose=""):
        return f"otp:{kind}:{purpose}:{identifier}"

    @staticmethod
    def _digest(identifier, purpose, code):
        # Le code n'est jamais écrit en clair dans Redis.
        return salted_hmac(
            "users.otp", f"{purpose}:{identifier}:{code}", algorithm="sha256"
        ).hexdigest()

    @staticmethod
    def _refuse_if_blocked(identifier, purpose):
        key = OTPService._key("blocked", identifier, purpose)
        if cache.get(key):
            raise OTPLimited(wait=cache.ttl(key))

    @staticmethod
    def _count_send(identifier):
        # Tous usages confondus : c'est la boîte (ou le téléphone) du destinataire qu'on
        # protège, et le coût des SMS.
        for window, limit in (
            (settings.OTP_SEND_WINDOW_MINUTES * 60, settings.OTP_SENDS_PER_WINDOW),
            (DAY_SECONDS, settings.OTP_SENDS_PER_DAY),
        ):
            key = OTPService._key(f"sends_{window}", identifier)
            if _increment(key, window) > limit:
                raise OTPLimited(wait=cache.ttl(key))

    @staticmethod
    def generate_otp(
        identifier,
        channel="sms",
        purpose="",
        message="Votre code Senta'a : {otp}",
        email_label="de connexion",
        deliver=True,
    ):
        """
        Génère un code valable 5 min et l'envoie par SMS ou email selon `channel`.
        `identifier` est le numéro (channel='sms') ou l'email (channel='email') du
        destinataire. Lève `OTPLimited` au-delà des limites d'envoi ou pendant un blocage.

        `purpose` isole un code de celui de connexion (vide) : un code n'est accepté que pour
        l'usage pour lequel il a été envoyé. `message` : texte du SMS. `email_label` : usage
        annoncé dans l'email (« votre code de connexion »).

        `deliver=False` : aucun compte ne correspond. Tout se passe à l'identique, limites
        comprises, sauf l'envoi : la réponse ne dit pas si le compte existe.
        """
        OTPService._refuse_if_blocked(identifier, purpose)
        OTPService._count_send(identifier)

        # Générateur cryptographique ; randbelow(1_000_000) → 0..999999, complété à 6
        # chiffres (les codes à zéros de tête sont valides).
        otp = f"{secrets.randbelow(1_000_000):06d}"
        cache.set(
            OTPService._key("code", identifier, purpose),
            OTPService._digest(identifier, purpose, otp),
            timeout=CODE_TTL_SECONDS,
        )
        cache.delete(OTPService._key("attempts", identifier, purpose))

        if not deliver:
            return

        if channel == "email":
            # Pas de switch dédié comme SMS_BACKEND : EMAIL_BACKEND (settings.py, piloté par
            # EMAIL_HOST) gère déjà "console en dev/tests, SMTP réel en prod".
            try:
                OTPEmailService.send_otp_email(identifier, otp, label=email_label)
            except EmailDeliveryError as exc:
                raise OTPSendError(str(exc)) from exc
            return

        backend = getattr(settings, "SMS_BACKEND", "console")
        if backend == "twilio":
            try:
                TwilioSMSService.send_sms(identifier, message.format(otp=otp))
            except SMSDeliveryError as exc:
                raise OTPSendError(str(exc)) from exc
        else:
            # Backend "console" : utilisé en dev/tests, aucun appel réseau.
            logger.info("DEBUG: Code OTP pour %s est %s", identifier, otp)

    @staticmethod
    def verify_otp(identifier, otp_code, purpose=""):
        """
        Vérifie le code envoyé à `identifier` et le consomme. Au dernier essai raté permis,
        le code est détruit et le destinataire bloqué pour cet usage : même un code juste est
        ensuite refusé (`OTPLimited`), et aucun nouveau code n'est envoyé.
        """
        OTPService._refuse_if_blocked(identifier, purpose)
        code_key = OTPService._key("code", identifier, purpose)
        # Compté avant la comparaison : des essais simultanés ne dépassent pas la limite.
        attempts = _increment(
            OTPService._key("attempts", identifier, purpose), CODE_TTL_SECONDS
        )
        if attempts <= settings.OTP_MAX_ATTEMPTS and constant_time_compare(
            cache.get(code_key) or "",
            OTPService._digest(identifier, purpose, otp_code),
        ):
            # `delete` ne renvoie True qu'une fois : usage unique, même en simultané.
            return bool(cache.delete(code_key))

        if attempts >= settings.OTP_MAX_ATTEMPTS:
            cache.delete(code_key)
            cache.set(
                OTPService._key("blocked", identifier, purpose),
                1,
                timeout=settings.OTP_BLOCK_MINUTES * 60,
            )
        return False
