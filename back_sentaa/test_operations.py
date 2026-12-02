"""Tests de l'exploitation (SPEC-08 lot 1) : sondes /healthz et remontée Sentry."""

import json
import logging
import time
from unittest.mock import patch

import pytest
import sentry_sdk
from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError
from django.urls import path
from django.urls import reverse
from redis.exceptions import ConnectionError as RedisConnectionError
from sentry_sdk.transport import Transport

from back_sentaa.health import HEARTBEAT_CACHE_KEY
from back_sentaa.health import celery_heartbeat
from back_sentaa.observability import PHONE_PLACEHOLDER
from back_sentaa.observability import init_sentry
from back_sentaa.observability import scrub_phone_numbers

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _reset_heartbeat():
    cache.delete(HEARTBEAT_CACHE_KEY)
    yield
    cache.delete(HEARTBEAT_CACHE_KEY)


def _get(client, name):
    response = client.get(reverse(name))
    return response, response.json()


# --- /healthz -----------------------------------------------------------------------------


def test_healthz_ok_when_database_redis_and_celery_heartbeat_are_fine(client):
    celery_heartbeat()

    response, body = _get(client, "healthz")

    assert response.status_code == 200
    assert body == {
        "status": "ok",
        "checks": {"database": "ok", "redis": "ok", "celery": "ok"},
    }
    assert "no-cache" in response["Cache-Control"]


def test_healthz_fails_when_database_is_unreachable(client):
    celery_heartbeat()
    with patch(
        "back_sentaa.health.connection.cursor",
        side_effect=OperationalError("could not connect to server: secret-host"),
    ):
        response, body = _get(client, "healthz")

    assert response.status_code == 503
    assert body["status"] == "error"
    assert body["checks"]["database"] == "error"
    # Sonde publique : jamais le détail de l'erreur.
    assert "secret-host" not in response.content.decode()


def test_healthz_fails_when_redis_is_unreachable(client):
    celery_heartbeat()
    with patch(
        "back_sentaa.health.cache.set",
        side_effect=RedisConnectionError("Connection refused"),
    ):
        response, body = _get(client, "healthz")

    assert response.status_code == 503
    assert body["checks"]["redis"] == "error"
    assert body["checks"]["database"] == "ok"


def test_healthz_fails_when_celery_never_beat(client):
    response, body = _get(client, "healthz")

    assert response.status_code == 503
    assert body["checks"]["celery"] == "missing"


def test_healthz_fails_when_celery_heartbeat_is_stale(client):
    too_old = time.time() - settings.HEALTHZ_CELERY_MAX_AGE_SECONDS - 1
    cache.set(HEARTBEAT_CACHE_KEY, too_old, timeout=None)

    response, body = _get(client, "healthz")

    assert response.status_code == 503
    assert body["checks"]["celery"] == "stale"


def test_healthz_accepts_heartbeat_just_under_the_threshold(client):
    recent = time.time() - settings.HEALTHZ_CELERY_MAX_AGE_SECONDS + 30
    cache.set(HEARTBEAT_CACHE_KEY, recent, timeout=None)

    response, body = _get(client, "healthz")

    assert response.status_code == 200
    assert body["checks"]["celery"] == "ok"


def test_healthz_rejects_post(client):
    assert client.post(reverse("healthz")).status_code == 405


# --- /healthz/live (healthcheck Docker) ---------------------------------------------------


def test_liveness_ignores_celery_so_workers_can_start(client):
    # Les workers attendent que `web` soit sain : la sonde Docker ne doit pas exiger Celery.
    response, body = _get(client, "healthz-live")

    assert response.status_code == 200
    assert body["checks"] == {"database": "ok", "redis": "ok"}


def test_liveness_fails_when_database_is_unreachable(client):
    with patch(
        "back_sentaa.health.connection.cursor",
        side_effect=OperationalError("down"),
    ):
        response, body = _get(client, "healthz-live")

    assert response.status_code == 503
    assert body["checks"]["database"] == "error"


def test_liveness_fails_when_redis_is_unreachable(client):
    with patch(
        "back_sentaa.health.cache.set",
        side_effect=RedisConnectionError("Connection refused"),
    ):
        response, body = _get(client, "healthz-live")

    assert response.status_code == 503
    assert body["checks"]["redis"] == "error"


def test_probes_are_not_redirected_to_https(client, settings):
    # Le healthcheck Docker passe en HTTP : une redirection 301 serait prise pour un succès.
    settings.SECURE_SSL_REDIRECT = True

    assert client.get(reverse("healthz-live")).status_code == 200
    assert client.get(reverse("healthz")).status_code in (200, 503)
    assert client.get("/api/categories/").status_code == 301


def test_heartbeat_is_scheduled_every_minute():
    entry = settings.CELERY_BEAT_SCHEDULE["celery-heartbeat"]

    assert entry["task"] == celery_heartbeat.name
    assert entry["schedule"] == 60.0
    assert "back_sentaa.health" in settings.CELERY_IMPORTS


# --- Sentry : masquage des numéros de téléphone -------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "+237670000001",
        "+237 6 70 00 00 01",
        "+237-670-000-001",
        "00237670000001",
        "237670000001",
        "670000001",
        "6 70 00 00 01",
        "233445566",
        "+33612345678",
    ],
)
def test_scrub_masks_phone_numbers(raw):
    scrubbed = scrub_phone_numbers(f"Échec OTP pour {raw}.")

    assert scrubbed == f"Échec OTP pour {PHONE_PLACEHOLDER}."


@pytest.mark.parametrize(
    "raw",
    [
        "Commande 1234 : 50000.00 XAF",
        "transaction 6f1c2a90-4b7e-4c1d-9a3e-670000001abc",
        "ref a670000001b",
        "2026-12-02T10:15:00Z",
        "notre code 67000",
    ],
)
def test_scrub_keeps_values_that_are_not_phone_numbers(raw):
    assert scrub_phone_numbers(raw) == raw


def test_scrub_walks_nested_structures():
    event = {
        "exception": {"values": [{"value": "User +237670000001 introuvable"}]},
        "stacktrace": {"frames": [{"vars": {"phone": "'+237690000002'", "n": 3}}]},
        "breadcrumbs": {"values": [{"message": "OTP envoyé à 655443322"}]},
        "request": {"data": {"phone_number": "+237670000001", "amount": "5000"}},
    }

    dumped = json.dumps(scrub_phone_numbers(event))

    for number in ("670000001", "690000002", "655443322"):
        assert number not in dumped
    assert '"n": 3' in dumped
    assert '"amount": "5000"' in dumped


# --- Sentry : configuration et événements réels -------------------------------------------


@pytest.fixture
def sentry_events(monkeypatch):
    """Initialise vraiment le SDK avec un transport qui garde les événements en mémoire."""
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            for item in envelope.items:
                if item.type == "event":
                    events.append(item.payload.json)

    real_init = sentry_sdk.init
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        lambda **kwargs: real_init(transport=MemoryTransport, **kwargs),
    )
    init_sentry(dsn="https://public@sentry.invalid/1", environment="test")
    yield events
    sentry_sdk.get_client().close()
    real_init()  # client inerte pour la suite des tests


def test_init_sentry_never_sends_personal_data():
    with patch("sentry_sdk.init") as sentry_init:
        init_sentry(dsn="https://public@sentry.invalid/1", environment="staging")

    kwargs = sentry_init.call_args.kwargs
    collection = kwargs["data_collection"]
    assert "send_default_pii" not in kwargs
    assert collection["user_info"] is False
    assert collection["http_bodies"] == []
    assert collection["cookies"] == {"mode": "off"}
    assert collection["database_query_data"] is False
    assert kwargs["environment"] == "staging"
    assert kwargs["before_send"] is not None
    integrations = {type(i).__name__ for i in kwargs["integrations"]}
    assert {
        "DjangoIntegration",
        "CeleryIntegration",
        "LoggingIntegration",
    } <= integrations


def test_escrow_error_log_reaches_sentry_without_phone_number(sentry_events):
    logging.getLogger("escrow.tasks").error(
        "Reversement en échec pour le vendeur %s", "+237670000001"
    )

    assert len(sentry_events) == 1
    event = sentry_events[0]
    assert event["logger"] == "escrow.tasks"
    assert event["level"] == "error"
    assert "670000001" not in json.dumps(event)
    assert "user" not in event


def test_info_log_is_not_sent_to_sentry(sentry_events):
    logging.getLogger("escrow.tasks").info("Réconciliation terminée")

    assert sentry_events == []


@shared_task
def _failing_task(phone):
    raise RuntimeError(f"Paiement refusé pour {phone}")


def test_celery_task_exception_reaches_sentry_without_phone_number(sentry_events):
    _failing_task.apply(args=["+237670000001"])

    exceptions = [
        value["value"]
        for event in sentry_events
        for value in event.get("exception", {}).get("values", [])
    ]
    assert any("Paiement refusé pour" in value for value in exceptions)
    assert all("670000001" not in json.dumps(event) for event in sentry_events)


def _failing_view(request):
    raise RuntimeError("Vue en échec pour +237670000001")


urlpatterns = [path("boom", _failing_view)]


def test_view_exception_reaches_sentry_without_phone_number(
    sentry_events, client, settings
):
    settings.ROOT_URLCONF = __name__
    client.raise_request_exception = False

    response = client.get("/boom")

    assert response.status_code == 500
    assert len(sentry_events) == 1
    event = sentry_events[0]
    assert event["exception"]["values"][-1]["type"] == "RuntimeError"
    assert "670000001" not in json.dumps(event)
    assert "user" not in event
