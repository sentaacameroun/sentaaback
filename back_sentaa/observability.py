"""Remontée des erreurs vers Sentry (SPEC-08, R-78).

Sentry n'est initialisé que si `SENTRY_DSN` est défini : en dev et en CI, rien ne part.
Aucune donnée personnelle n'est envoyée. `DATA_COLLECTION` remplace `send_default_pii=False`
(option dépréciée par le SDK) et coupe en plus les corps de requête, qui contiennent numéros
et codes OTP. `scrub_event` masque ensuite les numéros de téléphone partout où ils
apparaissent encore (messages d'erreur, variables locales, breadcrumbs). Le numéro de
téléphone est l'identifiant de connexion des utilisateurs.
"""

import logging
import re

# Numéro international (+XXX…, 8 à 15 chiffres) ou camerounais, avec ou sans indicatif
# (6XXXXXXXX / 2XXXXXXXX, 9 chiffres). Les séparateurs espace, point et tiret sont tolérés.
# Les bornes évitent de masquer une suite de chiffres collée à des lettres (UUID, hash).
_PHONE_RE = re.compile(
    r"(?<![\w+])"
    r"(?:\+\d(?:[\s.-]?\d){7,14}|(?:(?:00)?237[\s.-]?)?[26](?:[\s.-]?\d){8})"
    r"(?!\w)"
)
PHONE_PLACEHOLDER = "[téléphone masqué]"

# Le SDK remplit les champs omis avec des valeurs permissives : tout est donc explicite.
DATA_COLLECTION = {
    "user_info": False,
    "cookies": {"mode": "off"},
    # Mêmes exclusions que `send_default_pii=False` (adresses IP des proxys, utilisateur).
    "http_headers": {
        "request": {
            "mode": "denylist",
            "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
        }
    },
    "http_bodies": [],
    "url_query_params": {"mode": "denylist", "terms": ["phone"]},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    # Les variables locales aident au diagnostic ; celles qui portent un numéro ou un code
    # OTP sont masquées en plus de la liste intégrée (token, password, secret…).
    "stack_frame_variables": {"mode": "denylist", "terms": ["phone", "otp"]},
}

# Bruit sans valeur : requêtes de robots avec un en-tête Host inconnu.
_IGNORED_LOGGERS = ("django.security.DisallowedHost",)


def scrub_phone_numbers(value):
    """Remplace les numéros de téléphone dans une structure JSON (dict, list, str)."""
    if isinstance(value, str):
        return _PHONE_RE.sub(PHONE_PLACEHOLDER, value)
    if isinstance(value, dict):
        return {key: scrub_phone_numbers(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_phone_numbers(item) for item in value]
    return value


def scrub_event(event, hint):
    """`before_send` Sentry : l'événement est déjà sérialisé en types JSON à ce stade."""
    return scrub_phone_numbers(event)


def init_sentry(dsn, environment, release=None, traces_sample_rate=0.0):
    import sentry_sdk
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.integrations.logging import ignore_logger

    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=release or None,
        data_collection=DATA_COLLECTION,
        traces_sample_rate=traces_sample_rate,
        before_send=scrub_event,
        before_send_transaction=scrub_event,
        integrations=[
            DjangoIntegration(),
            # monitor_beat_tasks reste désactivé : le battement de Celery est surveillé par
            # /healthz (voir back_sentaa/health.py), ce qui évite les Cron Monitors payants.
            CeleryIntegration(),
            # Tout log ERROR (dont ceux des tâches escrow) devient un événement Sentry ; les
            # logs INFO servent de contexte (breadcrumbs).
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
    )
    for name in _IGNORED_LOGGERS:
        ignore_logger(name)
