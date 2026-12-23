import hashlib
import hmac
import logging

from django.conf import settings
from django.db import models
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import mixins
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.serializers import DisputeCreateSerializer
from escrow.serializers import DisputeSerializer
from escrow.serializers import InitiatePaymentSerializer
from escrow.serializers import OrderCreateSerializer
from escrow.serializers import OrderSerializer
from escrow.services.collect import apply_verified_collect_result
from escrow.services.collect import CollectAlreadyInProgress
from escrow.services.collect import CollectError
from escrow.services.collect import CollectInitializationFailed
from escrow.services.collect import CollectPhoneRejected
from escrow.services.collect import CollectService
from escrow.services.collect import CollectVerificationPending
from escrow.services.collect import current_pending_collect
from escrow.services.collect import OrderNotPayable
from escrow.services.order_lifecycle import OrderLifecycleError
from escrow.services.order_lifecycle import OrderLifecycleService
from escrow.services.providers import is_provider_enabled
from escrow.services.providers import KPayClient
from escrow.services.providers import NotchPayClient
from escrow.services.providers import PaymentProviderError

logger = logging.getLogger(__name__)


def _payment_response_payload(txn):
    """
    Forme de réponse d'une collecte `pending` — partagée entre `initiate_payment` (nouvelle
    session ou reprise d'une session existante) et `pending_payment` (lecture seule). Ne
    renvoie jamais `raw_response` (spécifique au fournisseur, voir PR 7) : uniquement les
    champs normalisés dont le frontend a besoin pour compléter le paiement.
    """
    payload = {
        "reference": txn.external_ref,
        "status": txn.status,
        "payment_flow": txn.payment_flow,
    }
    if txn.checkout_url:
        payload["checkout_url"] = txn.checkout_url
    return payload


_NOT_DISPUTABLE = (
    "Un litige s'ouvre après la livraison, avant la fin du délai de réclamation"
)
_NOT_PAYABLE = "Cette commande n'est pas en attente de paiement"

# Traduction HTTP des refus de `CollectService.start` (codes et messages inchangés depuis
# l'extraction du service, SPEC-03 lot 2). Une sous-classe de `CollectError` absente d'ici
# retombe sur le 502 générique plutôt qu'en 500.
_COLLECT_ERROR_RESPONSES = {
    OrderNotPayable: (400, _NOT_PAYABLE),
    CollectVerificationPending: (
        409,
        "Paiement précédent en cours de vérification auprès du fournisseur, réessayez "
        "dans quelques minutes",
    ),
    CollectAlreadyInProgress: (
        409,
        "Un paiement est déjà en cours pour cette commande, réessayez",
    ),
    CollectInitializationFailed: (502, "Impossible d'initier le paiement, réessayez"),
    CollectPhoneRejected: (
        400,
        "Numéro refusé : vérifiez le numéro et choisissez l'opérateur (MTN ou Orange) "
        "auquel il appartient",
    ),
}


class OrderViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    # Ni update ni destroy (SPEC-04, R-03 ; règle #5) : `listing` détermine le
    # bénéficiaire du reversement. Toute évolution d'une commande passe par une action
    # dédiée ci-dessous et par `OrderLifecycleService`.
    queryset = Order.objects.all()
    serializer_class = OrderSerializer

    def get_serializer_class(self):
        if self.action == "create":
            return OrderCreateSerializer
        return OrderSerializer

    # Entrée réduite (`OrderCreateSerializer`), mais réponse complète : à refléter dans le
    # schéma OpenAPI, sinon un client généré ne verrait que les 4 champs d'entrée.
    @extend_schema(request=OrderCreateSerializer, responses={201: OrderSerializer})
    def create(self, request, *args, **kwargs):
        return super().create(request, *args, **kwargs)

    def get_queryset(self):
        user = self.request.user
        return (
            Order.objects.filter(models.Q(buyer=user) | models.Q(listing__seller=user))
            .select_related("listing__seller", "dispute")
            .prefetch_related("dispute__images")
        )

    @action(detail=True, methods=["post"])
    def initiate_payment(self, request, pk=None):
        order = self.get_object()
        if order.buyer != request.user:
            return Response({"error": "Action interdite"}, status=403)
        # Vérifié avant le corps de la requête (ordre des erreurs inchangé) ; le service
        # refait la garde pour rester sûr s'il est appelé ailleurs.
        if order.status != "pending":
            return Response({"error": _NOT_PAYABLE}, status=400)

        serializer = InitiatePaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # `phone_number`/`channel` absents ensemble (validés par le serializer) → mode page
        # hébergée explicite (KPay : GATEWAY, Mobile Money + cartes/PayPal) ; `return_url`
        # est alors garantie présente par le serializer.
        try:
            txn = CollectService.start(
                order,
                phone_number=serializer.validated_data.get("phone_number", ""),
                channel=serializer.validated_data.get("channel", ""),
                return_url=serializer.validated_data.get("return_url"),
                cancel_url=serializer.validated_data.get("cancel_url"),
            )
        except CollectError as exc:
            status, message = _COLLECT_ERROR_RESPONSES.get(
                type(exc), _COLLECT_ERROR_RESPONSES[CollectInitializationFailed]
            )
            return Response({"error": message}, status=status)

        # `payment_flow` est le signal explicite que le frontend doit tester ("redirect" =
        # ouvrir/rediriger vers `checkout_url` ; "ussd" = rien à afficher, l'acheteur reçoit
        # un push direct sur son téléphone) — jamais deviner à partir de la seule présence de
        # `checkout_url` : un futur fournisseur/mode pourrait ajouter un 3e cas (QR code...).
        return Response(_payment_response_payload(txn), status=202)

    @action(detail=True, methods=["get"])
    def pending_payment(self, request, pk=None):
        """
        Lecture seule de la collecte `pending` en cours pour cette commande, si elle existe —
        permet au frontend de retrouver une session de paiement déjà commencée (l'utilisateur
        a fermé l'app, perdu la connexion, etc.) sans déclencher de nouvel appel fournisseur.
        Même forme de réponse que `initiate_payment`. 404 s'il n'y a rien en cours.
        """
        order = self.get_object()
        if order.buyer != request.user:
            return Response({"error": "Action interdite"}, status=403)
        txn = current_pending_collect(order)
        if txn is None:
            return Response(status=404)
        return Response(_payment_response_payload(txn))

    @action(detail=True, methods=["post"])
    def confirm_reception(self, request, pk=None):
        order = self.get_object()
        if order.buyer != request.user:
            return Response({"error": "Action interdite"}, status=403)
        try:
            OrderLifecycleService.complete_and_release(order.id, actor=request.user)
        except OrderLifecycleError:
            message = (
                "Un litige est en cours sur cette commande"
                if order.status == Order.Status.DISPUTED
                else "La commande n'a pas encore été livrée"
            )
            return Response({"error": message}, status=400)
        return Response({"status": "Fonds libérés au vendeur"})

    @extend_schema(request=None, responses={200: OrderSerializer})
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Annulation par l'acheteur, tant que la commande n'est pas payée."""
        order = self.get_object()
        if order.buyer != request.user:
            return Response({"error": "Action interdite"}, status=403)
        try:
            OrderLifecycleService.cancel(order.id, actor=request.user)
        except OrderLifecycleError:
            return Response(
                {"error": "Cette commande est déjà payée, elle ne peut être annulée"},
                status=400,
            )
        return Response(self.get_serializer(self.get_object()).data)

    @extend_schema(request=DisputeCreateSerializer, responses={201: DisputeSerializer})
    @action(detail=True, methods=["post"])
    def dispute(self, request, pk=None):
        """L'acheteur conteste une commande livrée : les fonds restent bloqués jusqu'à la
        décision du staff. Envoi multipart si des photos (`images`) sont jointes."""
        order = self.get_object()
        if order.buyer != request.user:
            return Response({"error": "Action interdite"}, status=403)
        serializer = DisputeCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if order.status not in (Order.Status.DELIVERED, Order.Status.DISPUTED):
            return Response({"error": _NOT_DISPUTABLE}, status=400)
        try:
            dispute = OrderLifecycleService.open_dispute(
                order.id, request.user, **serializer.validated_data
            )
        except OrderLifecycleError:
            return Response({"error": _NOT_DISPUTABLE}, status=400)
        context = self.get_serializer_context()
        return Response(DisputeSerializer(dispute, context=context).data, status=201)


def _webhook_signature_ok(request, *, secret, header):
    """
    HMAC-SHA256 du corps brut, comparé à l'en-tête `header` (NotchPay et KPay).

    Secret vide : refus hors DEBUG (SPEC-03, R-24). Avant, un secret manquant en prod
    désactivait la vérification en silence (fail-open) ; le check `escrow.E002` bloque
    désormais aussi le démarrage dans ce cas. En DEBUG seulement, vide = pas de vérification.
    """
    if not secret:
        return bool(settings.DEBUG)
    received = request.headers.get(header, "")
    if not received:
        return False
    expected = hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(received, expected)


class _CollectWebhookView(APIView):

    permission_classes = [AllowAny]

    def _process(self, *, reference, provider_reference, client):
        if not reference:
            return Response(status=400)

        try:
            with transaction.atomic():
                txn = (
                    PaymentTransaction.objects.select_for_update()
                    .filter(external_ref=reference)
                    .first()
                )
                if txn is None or txn.status != "pending":
                    # Référence inconnue, ou déjà traitée par un appel webhook précédent :
                    # idempotent dans les deux cas.
                    return Response(status=200)

                if (
                    txn.provider_reference
                    and txn.provider_reference != provider_reference
                ):
                    # `provider_reference` reçu dans le webhook comparé à celui stocké à la
                    # CRÉATION du paiement (initiate_payment), pas à un champ dérivé du
                    # payload webhook lui-même. Sans ce garde-fou, un attaquant disposant d'un
                    # paiement réellement complété chez lui (même minime, même sur une autre
                    # commande) pourrait rejouer sa `provider_reference` (réelle, donc
                    # `verify_payment` réussirait) contre le `reference`/`merchant_reference`
                    # d'une AUTRE transaction pour la créditer sans paiement correspondant —
                    # il ne peut pas deviner à l'avance la `provider_reference` que le
                    # fournisseur a attribuée à CETTE transaction précise. Vide (transactions
                    # créées avant ce correctif) ne bloque pas : la re-vérification live via
                    # `verify_payment` reste la seule mitigation pour ces lignes-là.
                    logger.warning(
                        "Webhook %s : provider_reference reçu (%s) ne correspond pas à "
                        "celui enregistré à la création pour la transaction %s ; rejeté",
                        client.name,
                        provider_reference,
                        txn.id,
                    )
                    return Response(status=400)

                if txn.provider and txn.provider != client.name:
                    logger.warning(
                        "Webhook %s reçu pour la transaction %s, traitée par %s ; ignoré",
                        client.name,
                        txn.id,
                        txn.provider,
                    )
                    return Response(status=200)

                try:
                    verified = client.verify_payment(provider_reference)
                except PaymentProviderError:
                    logger.exception(
                        "Échec de vérification %s pour %s", client.name, reference
                    )
                    return Response(status=502)

                apply_verified_collect_result(txn, verified)
        except Exception:
            logger.exception(
                "Erreur inattendue lors du traitement du webhook %s", client.name
            )
            return Response(status=500)

        return Response(status=200)


class MobileMoneyWebhookView(_CollectWebhookView):
    """Webhook NotchPay (fournisseur historique) — endpoint conservé tel quel :
    `/mobile-money-webhook/`."""

    @staticmethod
    def _signature_ok(request):
        return _webhook_signature_ok(
            request,
            secret=getattr(settings, "NOTCHPAY_WEBHOOK_HASH", ""),
            header="x-notch-signature",
        )

    def post(self, request):
        if not self._signature_ok(request):
            logger.warning("Webhook NotchPay rejeté : signature absente ou invalide")
            return Response(status=401)

        data = request.data.get("data", {})
        return self._process(
            reference=data.get("merchant_reference"),
            provider_reference=data.get("reference"),
            client=NotchPayClient(),
        )


class KPayWebhookView(_CollectWebhookView):
    """Webhook KPay — `/kpay-webhook/`. Répond 404 tant que KPay est désactivé
    (`settings.KPAY_ENABLED`) : les collectes KPay encore ouvertes convergent alors par la
    réconciliation Celery, qui interroge KPay directement."""

    @staticmethod
    def _signature_ok(request):
        return _webhook_signature_ok(
            request,
            secret=getattr(settings, "KPAY_WEBHOOK_SECRET", ""),
            header="x-kpay-signature",
        )

    def post(self, request):
        if not is_provider_enabled(KPayClient.name):
            return Response(status=404)
        if not self._signature_ok(request):
            logger.warning("Webhook KPay rejeté : signature absente ou invalide")
            return Response(status=401)

        event = request.data.get("event", "")
        if not event.startswith("payment."):
            return Response(status=200)

        return self._process(
            reference=request.data.get("externalId"),
            provider_reference=request.data.get("paymentId"),
            client=KPayClient(),
        )
