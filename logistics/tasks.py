import logging

from celery import shared_task

from logistics.models import Delivery

logger = logging.getLogger(__name__)


@shared_task(
    autoretry_for=(Exception,),
    retry_backoff=30,
    retry_backoff_max=300,
    max_retries=5,
)
def notify_nearby_couriers_task(delivery_id):
    """
    Dispatch d'une livraison aux coursiers proches, hors de la transaction qui a crédité le
    paiement (SPEC-03, R-26) : une panne du channel layer (Redis) ne peut plus annuler le
    crédit, et le dispatch est relancé (5 tentatives espacées). Au-delà, la livraison reste
    réclamable par tout coursier (`claim/`) ou assignable par le staff (`assign/`) : le push
    n'est qu'une optimisation.
    """
    from logistics.services import notify_nearby_couriers

    delivery = Delivery.objects.filter(pk=delivery_id).first()
    if delivery is None:
        logger.warning("Dispatch : livraison %s introuvable, ignorée", delivery_id)
        return
    if delivery.status != "pending_assignment":
        # Déjà prise entre-temps (claim/assign) : inutile de la rediffuser.
        return
    notify_nearby_couriers(delivery)
