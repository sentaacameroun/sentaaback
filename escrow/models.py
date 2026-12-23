import uuid

from django.conf import settings
from django.db import models

from marketplace.models import Listing


class Order(models.Model):
    """
    Gère le cycle de vie contractuel entre acheteur et vendeur.
    """

    STATUS_CHOICES = (
        ("pending", "En attente de paiement"),
        ("paid_escrow", "Payé (Fonds bloqués)"),
        ("shipped", "Expédié"),
        # Étape intermédiaire (PR 3) : le coursier a livré (code saisi), mais les fonds
        # ne sont pas encore libérés. Seule la confirmation acheteur (complete_and_release)
        # fait passer delivered → completed. Voir escrow/services/order_lifecycle.py.
        ("delivered", "Livré (En attente confirmation acheteur)"),
        ("received", "Reçu (Validation acheteur)"),
        ("completed", "Terminé (Fonds libérés)"),
        ("disputed", "En litige"),
        ("refunded", "Remboursé"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchases"
    )
    listing = models.ForeignKey(
        Listing, on_delete=models.PROTECT, related_name="orders"
    )
    # Traçabilité : si la commande vient d'une négociation acceptée (marketplace.Offer),
    # item_price est calculé sur offer.proposed_price plutôt que listing.price (voir
    # OrderCreateSerializer.create, escrow/serializers.py).
    offer = models.ForeignKey(
        "marketplace.Offer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
    )

    # Montants
    item_price = models.DecimalField(max_digits=12, decimal_places=2)
    shipping_fee = models.DecimalField(max_digits=12, decimal_places=2, default=1)
    service_fee = models.DecimalField(
        max_digits=12, decimal_places=2
    )  # Commission Senta'a
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="pending", db_index=True
    )

    # Point de livraison en coordonnées GPS (pas d'adresse texte comme source de vérité)
    destination_latitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True
    )
    destination_longitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True
    )
    destination_label = models.CharField(max_length=255, blank=True)

    paid_at = models.DateTimeField(null=True, blank=True)
    payout_at = models.DateTimeField(null=True, blank=True)

    # Déduplication des rappels Celery (notifications/tasks.py) : ne relancer qu'une fois.
    payment_reminder_sent_at = models.DateTimeField(null=True, blank=True)
    reception_reminder_sent_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]


class Payout(models.Model):
    """
    Intention de reversement (SPEC-02), enregistrée dans la MÊME transaction que la décision
    métier (commande clôturée, livraison confirmée), puis exécutée de façon asynchrone par
    `escrow.services.payouts.execute_payout`. Chaque appel au fournisseur est tracé à part,
    par une `PaymentTransaction` liée (une ligne par tentative).

        requested ──▶ submitted ──▶ succeeded
            ▲             │
            └── relance ──┴──▶ failed

    `submitted` est écrit AVANT l'appel réseau. Un `submitted` sans `provider_reference` est
    donc un appel dont l'issue est inconnue : il n'est jamais relancé automatiquement.
    """

    KINDS = (("seller", "Vendeur"), ("courier", "Livreur"))
    STATUS_REQUESTED = "requested"
    STATUS_SUBMITTED = "submitted"
    STATUS_SUCCEEDED = "succeeded"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = (
        (STATUS_REQUESTED, "À envoyer"),
        (STATUS_SUBMITTED, "Envoyé, en attente de confirmation"),
        (STATUS_SUCCEEDED, "Payé"),
        (STATUS_FAILED, "Échoué"),
        (STATUS_CANCELLED, "Annulé"),
    )
    HOLD_NO_ACCOUNT = "no_account"
    HOLD_CHANNEL = "channel_unavailable"
    HOLD_REASONS = (
        (HOLD_NO_ACCOUNT, "Pas de compte de paiement vérifié"),
        (HOLD_CHANNEL, "Retraits indisponibles chez cet opérateur"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="payouts",
        verbose_name="commande",
    )
    kind = models.CharField("bénéficiaire", max_length=10, choices=KINDS)
    beneficiary = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="payouts",
        verbose_name="utilisateur payé",
    )
    # Vide tant que le bénéficiaire n'a pas de compte vérifié (fonds conservés). Figé dès le
    # premier envoi ; seule une relance manuelle ou une mise en attente permet d'en changer.
    payout_account = models.ForeignKey(
        "users.PayoutAccount",
        on_delete=models.PROTECT,
        related_name="payouts",
        null=True,
        blank=True,
        verbose_name="compte de paiement",
    )
    amount = models.DecimalField("montant", max_digits=12, decimal_places=2)
    # `release:{order}` / `courier_payout:{delivery}` : une seule intention possible.
    idempotency_key = models.CharField("clé d'idempotence", max_length=255, unique=True)
    status = models.CharField(
        "statut",
        max_length=10,
        choices=STATUS_CHOICES,
        default=STATUS_REQUESTED,
        db_index=True,
    )
    hold_reason = models.CharField(
        "motif d'attente", max_length=20, choices=HOLD_REASONS, blank=True
    )
    # De l'argent est peut-être déjà parti (reprise de l'historique, transfert annulé après
    # coup, rattachement manuel…). Interdit toute relance automatique, et toute relance
    # manuelle sans attestation d'une vérification chez le fournisseur.
    uncertain = models.BooleanField("à vérifier chez le fournisseur", default=False)
    # Envois depuis la dernière (re)lance : borne la relance automatique.
    attempts = models.PositiveSmallIntegerField("envois", default=0)
    # `requested` : pas d'envoi avant cette date. `submitted` : prochaine vérification.
    next_attempt_at = models.DateTimeField("prochaine action", null=True, blank=True)
    last_error = models.TextField("dernière erreur", blank=True)
    provider = models.CharField("fournisseur", max_length=20, blank=True)
    provider_reference = models.CharField(
        "référence fournisseur", max_length=150, blank=True
    )
    submitted_at = models.DateTimeField("envoyé le", null=True, blank=True)
    completed_at = models.DateTimeField("payé le", null=True, blank=True)
    # Dernière alerte envoyée : évite d'alerter à chaque passage de la tâche planifiée.
    alerted_at = models.DateTimeField("alerté le", null=True, blank=True)
    created_at = models.DateTimeField("créé le", auto_now_add=True)
    updated_at = models.DateTimeField("modifié le", auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "reversement"
        verbose_name_plural = "reversements"
        permissions = [("relaunch_payout", "Peut relancer un reversement")]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount__gt=0), name="payout_amount_positive"
            )
        ]

    def __str__(self):
        return f"{self.get_kind_display()} — commande {str(self.order_id)[:8].upper()}"


class PaymentTransaction(models.Model):
    """
    Trace brute des échanges avec les fournisseurs de paiement Mobile Money (NotchPay, KPay,
    MoneyFusion — voir escrow/services/providers/, chaîne de fallback avec résilience
    automatique en cas d'indisponibilité d'un fournisseur).
    """

    TRANSACTION_TYPES = (
        ("collect", "Collecte (paiement acheteur)"),
        ("withdraw", "Reversement (paiement vendeur)"),
        ("courier_payout", "Reversement (paiement livreur)"),
    )
    STATUS_CHOICES = (
        ("pending", "En attente"),
        ("successful", "Réussi"),
        ("failed", "Échoué"),
    )
    # Canal abstrait, indépendant du fournisseur ayant traité la transaction — chaque
    # fournisseur traduit vers son propre code (voir escrow/services/providers/*.py).
    CHANNELS = (("mtn", "MTN MoMo"), ("orange", "Orange Money"))
    PROVIDERS = (
        ("notchpay", "NotchPay"),
        ("kpay", "KPay"),
        ("moneyfusion", "MoneyFusion"),
    )
    # Reprise valeurs de escrow.services.providers.base.FLOW_REDIRECT/FLOW_USSD, dupliquées
    # ici plutôt qu'importées (même choix que PROVIDERS/CHANNELS ci-dessus : le modèle ne
    # dépend jamais de services/).
    PAYMENT_FLOWS = (
        ("redirect", "Page hébergée (redirection)"),
        ("ussd", "Push USSD direct"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # PROTECT : le journal financier ne doit jamais être supprimé par cascade quand une
    # Order est supprimée. Toute tentative de suppression d'une commande ayant des
    # transactions lève une IntegrityError au niveau base (voir escrow/tests.py).
    order = models.ForeignKey(
        Order, on_delete=models.PROTECT, related_name="transactions"
    )
    # Reversement dont cette ligne trace UNE tentative (vide pour une collecte).
    payout = models.ForeignKey(
        Payout,
        on_delete=models.PROTECT,
        related_name="transactions",
        null=True,
        blank=True,
    )
    transaction_type = models.CharField(
        max_length=20, choices=TRANSACTION_TYPES, default="collect"
    )
    # Référence interne générée par Senta'a (idempotence), propagée tel quel au fournisseur
    # retenu par le router — stable quel que soit le fournisseur ayant effectivement traité
    # l'opération.
    external_ref = models.CharField(max_length=100, unique=True, null=True, blank=True)
    # Clé d'idempotence applicative : garantit qu'une même opération (collecte, reversement)
    # ne peut produire qu'une seule ligne, via une contrainte unique en base plutôt qu'une
    # simple garde applicative. Nullable en transition (lignes créées avant l'ajout du champ).
    idempotency_key = models.CharField(
        max_length=255, unique=True, null=True, blank=True
    )
    # Fournisseur ayant effectivement traité la transaction, et sa propre référence (son id/
    # token) — distincte de `external_ref`, utile pour la traçabilité/réconciliation avec le
    # tableau de bord du fournisseur. `blank=True` pour compatibilité avec les lignes créées
    # avant l'ajout de ce champ.
    provider = models.CharField(max_length=20, choices=PROVIDERS, blank=True)
    provider_reference = models.CharField(max_length=150, blank=True)
    # Sous-ensemble normalisé de la `ProviderResult` reçue à la création d'une collecte
    # (`initiate_payment`) — persisté pour permettre une vraie REPRISE de paiement plus tard
    # (`OrderViewSet.pending_payment`, `_payment_response_payload`) sans avoir à re-parser
    # `raw_response`, dont le format est spécifique à chaque fournisseur et n'est justement
    # jamais censé quitter le backend (voir PR 7, réponse `initiate_payment` réduite).
    checkout_url = models.URLField(max_length=500, blank=True)
    payment_flow = models.CharField(max_length=10, choices=PAYMENT_FLOWS, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    channel = models.CharField(max_length=10, choices=CHANNELS)
    phone_number = models.CharField(max_length=20, blank=True)

    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default="pending", db_index=True
    )
    is_success = models.BooleanField(default=False)
    raw_response = models.JSONField(null=True, blank=True)  # Pour le debug/audit

    reconciliation_attempts = models.PositiveSmallIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(status="pending", transaction_type="collect"),
                name="unique_pending_collect_per_order",
            ),
            # Garde-fou dur contre le double virement : une nouvelle tentative n'est
            # possible que si toutes les précédentes sont `failed`.
            models.UniqueConstraint(
                fields=["payout"],
                condition=models.Q(status__in=["pending", "successful"]),
                name="unique_live_transaction_per_payout",
            ),
        ]
