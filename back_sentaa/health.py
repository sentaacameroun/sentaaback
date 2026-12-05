"""Sondes de santé (SPEC-08, R-78).

- `/healthz/live` : base de données + Redis. Utilisée par le healthcheck Docker de `web`.
  Elle ne dépend pas de Celery : les workers attendent que `web` soit sain pour démarrer
  (`depends_on`), une sonde qui exigerait Celery bloquerait donc tout redémarrage.
- `/healthz` : la même chose + l'âge du dernier battement Celery. Utilisée par la sonde
  d'uptime externe (Better Stack). Le battement est planifié par beat et exécuté par un
  worker : un battement trop vieux signale que beat **ou** les workers sont arrêtés.

Les réponses ne contiennent que l'état de chaque composant, jamais le détail d'une erreur
(la sonde complète est publique). Le détail part dans les logs en `WARNING`.
"""

import logging
import time

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

logger = logging.getLogger(__name__)

HEARTBEAT_CACHE_KEY = "healthz:celery-heartbeat"
_REDIS_PROBE_KEY = "healthz:probe"

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_STALE = "stale"
STATUS_MISSING = "missing"


@shared_task(ignore_result=True)
def celery_heartbeat():
    # Sans expiration : la politique d'éviction de Redis (volatile-lru) ne touche qu'aux clés
    # qui ont un TTL, le battement ne peut donc pas disparaître sous la pression mémoire.
    cache.set(HEARTBEAT_CACHE_KEY, time.time(), timeout=None)


def _check_database():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        cursor.fetchone()
    return STATUS_OK


def _check_redis():
    cache.set(_REDIS_PROBE_KEY, "1", timeout=10)
    if cache.get(_REDIS_PROBE_KEY) != "1":
        raise RuntimeError("Redis n'a pas renvoyé la valeur écrite")
    return STATUS_OK


def _check_celery():
    last_beat = cache.get(HEARTBEAT_CACHE_KEY)
    if last_beat is None:
        return STATUS_MISSING
    if time.time() - float(last_beat) > settings.HEALTHZ_CELERY_MAX_AGE_SECONDS:
        return STATUS_STALE
    return STATUS_OK


def _run_checks(checks):
    results = {}
    for name, check in checks:
        try:
            results[name] = check()
        except Exception:
            logger.warning("healthz : le contrôle %s a échoué", name, exc_info=True)
            results[name] = STATUS_ERROR
    healthy = all(status == STATUS_OK for status in results.values())
    return JsonResponse(
        {"status": STATUS_OK if healthy else STATUS_ERROR, "checks": results},
        status=200 if healthy else 503,
    )


@never_cache
@require_safe
def liveness(request):
    return _run_checks([("database", _check_database), ("redis", _check_redis)])


@never_cache
@require_safe
def healthz(request):
    return _run_checks(
        [
            ("database", _check_database),
            ("redis", _check_redis),
            ("celery", _check_celery),
        ]
    )
