# SPEC-04 — Intégrité des données et autorisations

**Priorité** : P0 (lot 1), P1/P2 (lot 2) · **Remarques** : R-03, R-04, R-05, R-30, R-31,
R-32, R-33, R-34, R-35, R-36, R-39, R-40, R-41, R-43, R-44 · **Dépendances** : aucune.

## Contexte

La règle #4 (`CLAUDE.md`, `.claude/rules/security.md`) impose une permission objet explicite
sur tout ViewSet exposant update/destroy. Elle est respectée sur les annonces et les offres
d'emploi (PR 1), mais pas partout. Le cas le plus grave touche l'argent : la commande est
modifiable par l'API.

## Objectif

Aucun champ déterminant un bénéficiaire, un propriétaire ou un rattachement ne peut être
modifié par un client ; tout update/destroy compare explicitement `request.user` au
propriétaire ; aucune erreur métier prévisible ne produit un 500.

## Décisions à trancher

1. **Destination de livraison** (R-05) : modifiable jusqu'au paiement (avec recalcul de
   `shipping_fee`), ou jamais après création ? Recommandation : jamais — annuler et recréer.
2. **Négociation** (R-41) : autoriser une nouvelle offre après un refus (supprimer
   `unique_together` au profit d'une contrainte « une seule offre ouverte par acheteur et
   annonce ») ?
3. **Désactivation d'offre d'emploi** (R-33) : endpoint dédié `deactivate`/`activate`, ou
   `is_active` modifiable par le propriétaire ?
4. **Compte à double rôle** (R-34) : un recruteur peut-il aussi postuler ? Si oui, séparer
   « candidatures reçues » et « mes candidatures » (filtre `?role=`).

## Conception proposée

### Lot 1 — commande (P0, à livrer seul et vite)

- **R-03** : retirer `mixins.UpdateModelMixin` de `OrderViewSet`. Toute évolution d'une
  commande passe par une action dédiée et par `OrderLifecycleService`. Si la décision 1
  garde une modification de destination : action `update_destination` (acheteur, statut
  `pending`, recalcul serveur).
- **R-04** : `OrderSerializer.validate` utilise `data.get("listing")` ; `listing` devient
  `read_only` hors création (serializer de création distinct de celui de lecture).
- Ajouter `listing`, `destination_*`, `destination_label` aux champs non modifiables après
  création.

### Lot 2 — autres apps

| Remarque | Correctif |
|---|---|
| R-30 | `JobApplicationViewSet` : retirer `update`/`partial_update` (ou les réserver au candidat via `IsApplicant` sur `message` uniquement, statut `pending`) ; `destroy` = retrait de candidature par le candidat seulement. |
| R-31 | `job` en lecture seule après création. |
| R-32 | `JobOfferSerializer` : liste de champs explicite ; `company` forcé côté serveur à `request.user.company_profile` (jamais lu depuis l'entrée). |
| R-33 | Selon décision 3. |
| R-34 | Selon décision 4. |
| R-35 | `ConversationCreateSerializer.order` : queryset filtré sur les commandes dont l'utilisateur est acheteur ou vendeur ; `listing` filtré sur les annonces `active` (ou celles liées à une commande de l'utilisateur). |
| R-36 | `get_or_create_for_listing` dans `transaction.atomic()` avec verrou (ou contrainte unique sur `(listing, buyer, seller)` via un modèle explicite). |
| R-39 | Plus de suppression d'annonce ayant des commandes : `destroy` ⇒ archivage (`status="archived"`), ou 409 explicite. |
| R-40 | Queryset de `ListingViewSet` : `active` pour la lecture publique, toutes les annonces du vendeur pour ses propres actions (`?mine=1` ou `get_queryset` selon l'action) ; action `archive`. |
| R-41 | Selon décision 2. |
| R-43 | `OfferRespondSerializer` : `proposed_price` obligatoire pour `counter`, `> 0` ; `accept`/`reject` sous `select_for_update`. |
| R-44 | Reprendre la liste « Ouvert — durcissement » de `REFACTOR_PLAN.md` § admin : `Listing.seller` en lecture seule dans l'admin, Groupes et Jetons réservés au superutilisateur, refresh token masqué, `is_courier` non modifiable sur sa propre fiche, `Delivery.courier` en `PROTECT` (ou interdiction de supprimer un coursier ayant une livraison en cours). |

### Garde-fou transverse

Un test paramétré qui parcourt le routeur DRF et vérifie, pour chaque ViewSet exposant
`update`/`partial_update`/`destroy`, qu'une permission objet est déclarée et qu'un autre
utilisateur authentifié reçoit 403/404. Il empêche la régression sur les prochains
ViewSets.

## Fichiers concernés

`escrow/views.py`, `escrow/serializers.py`, `jobs/views.py`, `jobs/serializers.py`,
`jobs/permissions.py`, `chat/serializers.py`, `chat/views.py`, `chat/models.py`,
`marketplace/views.py`, `marketplace/serializers.py`, `marketplace/models.py`,
`*/admin.py` (R-44), `logistics/models.py` (R-44), migrations, tests correspondants.

## Hors scope

Machine à états de la commande (SPEC-01).

## Critères d'acceptation

- [ ] `PATCH /orders/{id}/` ⇒ 405.
- [ ] Un recruteur ne peut ni modifier ni supprimer une candidature reçue.
- [ ] Une offre d'emploi est toujours rattachée à l'entreprise de son auteur.
- [ ] Impossible d'ouvrir une conversation sur une commande dont on n'est pas partie.
- [ ] Supprimer une annonce ayant des commandes ne renvoie jamais 500.
- [ ] Le test transverse passe sur tous les ViewSets.

## Tests exigés (doivent échouer avant le correctif)

- Acheteur qui `PATCH` `listing` vers une annonce d'un autre vendeur ⇒ 405, reversement
  inchangé.
- Recruteur qui `PATCH`/`DELETE` une candidature reçue ⇒ 403/405.
- Candidat qui change `job` ⇒ refusé.
- Recruteur vérifié qui publie avec `company=<autre entreprise>` ⇒ entreprise ignorée.
- Tiers qui crée une conversation avec `order=<commande d'autrui>` ⇒ 400/403.
- `counter` sans prix ⇒ 400 ; prix `0` ⇒ 400.
- `DELETE` d'une annonce avec commande ⇒ 409 ou archivage, jamais 500.

## Migration et risques

- Retirer l'update sur `Order` peut casser un écran Flutter qui l'utilisait : vérifier les
  appels côté app avant le merge.
- R-36 avec contrainte unique : dédoublonner les conversations existantes avant migration.
