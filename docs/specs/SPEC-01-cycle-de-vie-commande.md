# SPEC-01 — Cycle de vie de la commande et sorties d'escrow

**Priorité** : P0 · **Remarques** : R-01, R-02, R-06, R-07, R-08, R-09, R-10, R-12, R-13,
R-14, R-42 · **Dépend de** : SPEC-02 (le remboursement réutilise le mécanisme d'intention de
reversement), SPEC-04 lot 1 (plus d'update sur `Order`).

## Contexte

PR 3 a centralisé la **clôture** (`OrderLifecycleService` : `shipped → delivered →
completed`). Mais seul le chemin heureux existe. Aujourd'hui :

- une annonce n'est jamais marquée `sold` et n'est pas réservée ⇒ plusieurs acheteurs payent
  le même article (R-01, R-02) ;
- une commande `pending` vit éternellement (R-06) ;
- aucun code n'écrit `disputed` ni `refunded` : pas d'annulation, pas de remboursement, pas de
  litige (R-07) ;
- si l'acheteur ne confirme pas, le vendeur n'est jamais payé (R-08) ;
- une livraison `failed` n'a aucun effet (R-09) ;
- les transitions sont écrites à trois endroits, en chaînes littérales (R-12, R-13) ;
- une offre acceptée reste applicable indéfiniment (R-42).

## Objectif

Toute commande atteint un état terminal (`completed`, `cancelled`, `refunded`) en un temps
borné, sans intervention manuelle sauf litige, et **toute** transition passe par
`OrderLifecycleService`.

## Décisions à trancher (développeur / produit)

1. **Unicité de l'article** : une annonce = un exemplaire (marquée `reserved` puis `sold`) ?
   Ou ajouter un stock (`quantity`) pour les vendeurs entreprises ?
2. **Moment de la réservation** : à la création de la commande (risque : réservations
   abusives jamais payées) ou au paiement (risque : deux paiements concurrents, il faut alors
   rembourser le second automatiquement) ? Recommandation : réservation à la création avec
   expiration courte (voir 3).
3. **Délais** :
   - expiration d'une commande `pending` non payée (proposition : 30 min, aligné sur
     `COLLECT_RECONCILIATION_MINUTES`, avec libération de la réservation) ;
   - délai d'expédition vendeur après `paid_escrow` avant annulation + remboursement
     automatique (proposition : 72 h) ;
   - délai de confirmation acheteur après `delivered` avant libération automatique au vendeur
     (proposition : 72 h, rappel à mi-délai), sauf litige ouvert.
4. **Litige** : qui peut l'ouvrir (acheteur uniquement ?), jusqu'à quand (avant libération
   automatique), avec quelles preuves (photos, message), et qui tranche (staff via l'admin) ?
   Issues possibles : libération au vendeur, remboursement total, remboursement partiel ?
5. **Remboursement** : rembourse-t-on `total_amount` (y compris `service_fee` et
   `shipping_fee`) ? Si le coursier est déjà payé (R-10), qui absorbe la livraison ?
6. **Paiement du coursier** (R-10) : à `delivered` (actuel) ou à `completed` ?
7. **Livraison échouée** (R-09) : réassignation à un autre coursier, retour au vendeur, ou
   remboursement direct ?
8. **Offres** (R-42) : durée de validité d'une offre acceptée (proposition : 48 h) et usage
   unique (une offre ⇒ au plus une commande).

## Conception proposée

### Machine à états unique

Statuts `Order` (constantes, `models.TextChoices`) :

```
pending ──pay──▶ paid_escrow ──ship──▶ shipped ──deliver──▶ delivered ──release──▶ completed
   │                 │                    │                     │
   │expire           │cancel(timeout      │delivery_failed      │dispute
   ▼                 ▼ vendeur)            ▼                     ▼
cancelled        refund_pending ◀──────────┴───────────── disputed ──resolve──▶ completed
                     │                                                   └──▶ refund_pending
                     ▼
                  refunded
```

- `OrderLifecycleService` expose une méthode par transition (`mark_paid`, `mark_shipped`,
  `mark_delivered`, `complete_and_release`, `expire`, `cancel`, `open_dispute`,
  `resolve_dispute`, `refund`). Une table `ALLOWED_TRANSITIONS` unique ; toute méthode :
  `transaction.atomic()` + `select_for_update()` + garde de statut source + idempotence
  (appel répété sur l'état cible = no-op).
- Plus **aucune** écriture de `Order.status` hors de ce service : `collect.py` appelle
  `mark_paid` (et `mark_paid` sur une commande non `pending` ⇒ remboursement automatique,
  R-14), `logistics.update_status` appelle `mark_shipped` (R-13).
- Supprimer `received` (statut mort) — migration de données : aucune ligne attendue,
  vérifier avant.
- Ajouter `cancelled` et `refund_pending`.

### Réservation de l'annonce (R-01, R-02)

- `Listing.status` gagne `reserved`. Création de commande : `select_for_update` sur
  l'annonce, refus si non `active`, passage `active → reserved` dans la même transaction.
- Contrainte unique partielle en base : au plus une commande « vivante » (`pending`,
  `paid_escrow`, `shipped`, `delivered`, `disputed`) par annonce. Garde-fou dur, pas
  seulement applicatif.
- `mark_paid` ⇒ `reserved → sold` ; `expire`/`cancel`/`refund` ⇒ `reserved|sold → active`
  (sauf décision contraire).

### Tâches planifiées

Une tâche Celery par délai (`expire_unpaid_orders`, `cancel_unshipped_orders`,
`auto_release_delivered_orders`), chacune appelant le service (jamais d'écriture directe),
idempotente et bornée par lots.

### Remboursement

Réutilise le mécanisme d'**intention de reversement** de SPEC-02 : nouveau
`transaction_type="refund"`, clé `refund:{order.id}`, destination = numéro et opérateur de la
collecte de l'acheteur (ici, contrairement à R-19, c'est correct). Une collecte par carte
(page hébergée KPay) ⇒ remboursement via l'API de remboursement du fournisseur si elle
existe, sinon file manuelle — à vérifier dans la doc KPay.

### Litige

Endpoint `POST /orders/{id}/dispute/` (acheteur, permission objet, statut `delivered` et
délai non écoulé), modèle `Dispute` (motif, description, pièces jointes images validées,
statut, décision, décideur, horodatages). Résolution uniquement par le staff (action admin
dédiée, journalisée), qui appelle `resolve_dispute`.

### Offres (R-42)

`Offer.accepted_at` + `expires_at` ; `OrderSerializer.create` n'applique qu'une offre
acceptée, non expirée, non consommée ; lien `Order.offer` en contrainte unique
(une offre ⇒ une commande).

## Fichiers concernés

`escrow/models.py`, `escrow/services/order_lifecycle.py`, `escrow/services/collect.py`,
`escrow/serializers.py`, `escrow/views.py`, `escrow/tasks.py`, `escrow/admin.py`,
`logistics/views.py` (appels au service uniquement), `marketplace/models.py`
(`Listing.status`, `Offer`), `back_sentaa/settings.py` (délais + beat), migrations,
tests `escrow/`, `logistics/`, `marketplace/`.

## Hors scope

Le ledger (SPEC-07), les reversements eux-mêmes (SPEC-02), la modération (SPEC-09).

## Critères d'acceptation

- [ ] `grep` : aucune écriture de `Order.status` hors de `order_lifecycle.py` (hors
      migrations et tests).
- [ ] Deux acheteurs ne peuvent pas avoir chacun une commande vivante sur la même annonce
      (contrainte en base).
- [ ] Toute commande non payée expire ; toute commande payée non expédiée est remboursée ;
      toute commande livrée non confirmée est libérée — aux délais décidés.
- [ ] Un paiement arrivant sur une commande expirée ou annulée déclenche un remboursement
      automatique, jamais un `paid_escrow`.
- [ ] `disputed` et `refunded` sont atteignables par l'application, pas seulement par
      l'admin.
- [ ] Revue `escrow-reviewer` : APPROUVÉ.

## Tests exigés (doivent échouer avant le correctif)

- Achat concurrent de la même annonce par deux acheteurs (un seul réussit).
- Transition invalide pour chaque méthode du service (ex. `cancel` sur `completed`).
- Appel répété de chaque transition (idempotence).
- Expiration : commande `pending` au-delà du délai ⇒ `cancelled` et annonce `active`.
- Paiement tardif sur commande `cancelled` ⇒ remboursement initié, commande inchangée.
- Libération automatique sans litige ; **pas** de libération si litige ouvert.
- Litige ouvert par un tiers ou par le vendeur ⇒ 403.
- Offre expirée ou déjà consommée ⇒ prix catalogue.
- `update_status` vers `picked_up` sur une commande `completed` ⇒ refus.

## Migration et risques

- Migration de `Order.status` (ajout de statuts, retrait de `received`) et de
  `Listing.status` (`reserved`). Vérifier l'absence de lignes `received` en prod avant.
- Commandes existantes en `paid_escrow` / `delivered` au déploiement : les nouvelles tâches
  vont les traiter immédiatement si les délais sont dépassés ⇒ prévoir une date de départ
  (`deadline_at` calculé à la migration) plutôt qu'un calcul sur `updated_at`.
- Le frontend Flutter doit gérer les nouveaux statuts : coordonner la sortie.
