# SPEC-09 — Performance, produit et qualité

**Priorité** : P1 (modération), P2/P3 (reste) · **Remarques** : R-37, R-38, R-66, R-67,
R-68, R-69, R-70, R-71, R-72, R-73, R-74, R-75 · **Dépendances** : aucune, sauf la
modération (SPEC-04 pour les permissions).

## Contexte

Ces points ne font pas perdre d'argent aujourd'hui, mais ils limitent la montée en charge
et la confiance sur une marketplace ouverte au grand public : requêtes N+1, recherche non
indexée, villes en texte libre, absence de modération, chat incomplet, couverture de tests
inégale.

## Objectif

Des listes qui coûtent un nombre constant de requêtes ; une recherche qui tient à
100 000 annonces ; des outils minimum de confiance (signaler, bloquer, modérer) ; une
couverture de tests homogène.

## Décisions à trancher

1. **Modération (R-72)** : modération a priori (annonce publiée après validation) ou a
   posteriori (signalement + retrait) ? Liste des catégories interdites ? Qui modère, avec
   quel délai ?
2. **Blocage** : un utilisateur bloqué ne peut plus écrire, faire d'offre, ou acheter au
   bloqueur ?
3. **Localisation (R-68)** : référentiel ville + quartier pour Douala et Yaoundé d'abord ?
   Ou position GPS de l'annonce avec recherche par rayon ?
4. **Langues (R-69)** : anglais requis au lancement (régions anglophones) ou plus tard ?
5. **Newsletter (R-73)** : la garder par email, la passer en push, ou la supprimer ?

## Conception proposée

### Performance

- **R-66** : annoter les querysets (`Exists` pour `is_favorited`, `Subquery`/`Count` pour
  `seller_completed_sales_count`, `Prefetch` de l'image principale pour les commandes,
  annotation `last_message`/`unread_count` pour les conversations). Tests
  `assertNumQueries` sur chaque liste (nombre constant quel que soit le nombre de lignes).
- **R-67** : extension `pg_trgm` + index GIN sur `title` (et `description` si nécessaire),
  ou `SearchVector` français + index ; mesurer avec un jeu de 100 000 annonces générées.
- **R-70** : filtrage des coursiers par boîte englobante en SQL (index sur
  `latitude`/`longitude`) avant le calcul exact, ou PostGIS si la géographie se développe.
- **R-71** : ne plus exposer `Delivery.id` auto-incrémenté (ajouter un `public_id` UUID ou
  utiliser `tracking_number` dans l'API).

### Confiance et produit

- **R-72** : modèles `Report` (cible : annonce, utilisateur, message ; motif ; statut) et
  `Block` ; file de modération dans l'admin ; masquage automatique d'une annonce au-delà de N
  signalements (selon décision 1).
- **R-38** : taille maximale du message (ex. 2 000 caractères) et limite de débit par
  utilisateur dans `ChatConsumer` ; détection optionnelle des numéros de téléphone dans les
  messages (contournement de l'escrow) — décision produit.
- **R-37** : événement WS `read` + endpoint `POST /conversations/{id}/read/` qui marque les
  messages reçus comme lus.
- **R-68** : selon décision 3 ; normaliser les valeurs existantes par migration de données.
- **R-69** : `gettext_lazy` sur les messages d'API, `LocaleMiddleware` déjà présent ; fichiers
  `fr`/`en`.
- **R-73** : selon décision 5 ; si conservée, une tâche par destinataire avec marqueur
  d'envoi (idempotence).
- **R-74** : remettre `confirmation_attempts` à zéro à l'expiration du verrouillage.

### Qualité (R-75)

- Vérifier et corriger les tests WebSocket signalés en échec en PR 5
  (`SynchronousOnlyOperation`) — utiliser `TransactionTestCase` / `database_sync_to_async`
  correctement.
- Couverture minimale par app (`pytest --cov`, seuil en CI) ; priorité à `chat`, `jobs`,
  `marketplace`.
- Test transverse des permissions (voir SPEC-04).

## Fichiers concernés

`marketplace/`, `escrow/serializers.py`, `chat/`, `logistics/services.py`,
`logistics/models.py`, `logistics/views.py`, `notifications/tasks.py`, nouvelle app
`moderation/` (ou dans `common/`), `back_sentaa/settings.py`, migrations, `locale/`, tests.

## Hors scope

Recommandations personnalisées, promotion payante (`is_promoted`), analytics produit.

## Critères d'acceptation

- [ ] Chaque endpoint de liste a un nombre de requêtes constant (test `assertNumQueries`).
- [ ] Une recherche sur 100 000 annonces répond en moins de 200 ms en staging.
- [ ] Un utilisateur peut signaler une annonce et bloquer un autre utilisateur ; le staff
      traite les signalements depuis l'admin.
- [ ] Les messages lus ne comptent plus dans `unread_count`.
- [ ] La suite de tests complète passe, WebSocket compris.

## Tests exigés

- `assertNumQueries` sur annonces, commandes, conversations (1 ligne vs 20 lignes : même
  nombre).
- Utilisateur bloqué qui envoie un message ou une offre ⇒ refus.
- Message WS au-delà de la taille maximale ⇒ rejeté.
- Marquage « lu » par un non-participant ⇒ 403.

## Migration et risques

- Normalisation des villes : conserver la valeur d'origine dans un champ séparé le temps de
  vérifier la correspondance.
- `pg_trgm` nécessite le droit `CREATE EXTENSION` sur la base de prod.
