# Revue backend Sentaa — décembre 2026

> Revue en lecture seule du code de `dev` (commit `6006eee`, identique à `feat/admin-ui`
> mergée). Aucun fichier applicatif modifié. Objectif : préparer l'ouverture au grand public
> camerounais.
>
> **Exécution** : suite complète `pytest` sur `dev` (Postgres + Redis du `docker-compose.yml`
> de dev) : **239 passed, 0 failed** (57 s, 7 avertissements de dépréciation). `ruff check .` :
> propre. Les constats sont issus de la lecture du code ; ceux marqués **confirmé (test)** ont
> en plus été reproduits par des tests jetables hors dépôt (R-03, R-04, R-30, R-32, R-35,
> R-39, R-41, R-43, R-50). Ceux encore marqués **à confirmer** doivent être prouvés par un
> test avant correction.
>
> Ce document **remplace l'audit d'août** (`docs/AUDIT_BACKEND.md`) pour l'état des lieux
> courant : une partie des bloquants de l'audit a été corrigée depuis (PR 1 à 8).

## Légende

| Priorité | Sens |
|---|---|
| **P0** | Bloquant avant ouverture au public (argent perdu/détourné, fuite de données, panne silencieuse) |
| **P1** | À traiter avant la montée en charge |
| **P2** | Dette réelle, planifiable |
| **P3** | Mineur / hygiène |

Statut de vérification : **confirmé** (lecture du code), **à confirmer** (test requis),
**décision** (choix produit/juridique, pas un bug), **suivi** (déjà tracé dans
`REFACTOR_PLAN.md`, rappelé pour exhaustivité).

Chaque remarque renvoie à la spec qui la traite (`docs/specs/`).

---

## Verdict

Le socle est sain : découpage par domaine, couche `services/`, `Decimal` partout,
webhooks idempotents, réservation de slot de collecte avant appel fournisseur, contrainte
unique partielle, réconciliation Celery bornée, journal financier en `PROTECT`, code de
livraison masqué au coursier, documents d'identité en accès restreint, discipline de
refactor (plan, revues, tests rouges avant correctif).

Le problème n'est pas la structure du code : **le produit n'a pas encore de modèle métier
complet pour l'escrow**. Le chemin heureux est très soigné ; les chemins d'échec
(annulation, remboursement, litige, expiration, article déjà vendu) n'existent pas. Pour une
plateforme dont la promesse est « ton argent est protégé », c'est le risque principal. Le
second est l'exploitation : un VPS unique, sans sauvegarde visible ni monitoring.

**Recommandation : ne pas ouvrir au public avant la résolution des P0.**

---

## A. Escrow — cycle de vie de la commande

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-01 | P0 | confirmé | Une annonce ne passe **jamais** en `sold` : aucun code applicatif n'écrit ce statut. Après paiement, l'annonce reste `active` et achetable. | `marketplace/models.py:57`, `escrow/services/collect.py` | SPEC-01 |
| R-02 | P0 | confirmé | Aucune réservation : plusieurs acheteurs peuvent créer **et payer** une commande sur le même article unique (pas de champ quantité). Le second acheteur reste bloqué en escrow sans voie de remboursement. | `escrow/serializers.py:51` (`validate` ne vérifie que `status == "active"`) | SPEC-01 |
| R-06 | P0 | confirmé | Les commandes `pending` n'expirent jamais (seul un rappel est envoyé). | `notifications/tasks.py::check_pending_escrow_payments` | SPEC-01 |
| R-07 | P0 | confirmé | Aucune annulation ni remboursement : `disputed` / `refunded` ne sont écrits nulle part (uniquement lus par l'admin et le dashboard). Vendeur qui n'expédie pas = argent de l'acheteur bloqué indéfiniment. | `escrow/models.py:24-25` | SPEC-01 |
| R-08 | P0 | décision | Pas de libération automatique : si l'acheteur ne confirme jamais la réception, le vendeur n'est jamais payé (rappel unique, pas de délai de clôture automatique). | `notifications/tasks.py::check_pending_reception_confirmations` | SPEC-01 |
| R-09 | P0 | confirmé | Livraison `failed` : aucune conséquence sur la commande (reste `paid_escrow`/`shipped`), aucun remboursement, aucune réassignation. | `logistics/views.py` (`TRANSITIONS`) | SPEC-01 |
| R-10 | P1 | décision | Le coursier est payé à `delivered`, **avant** la confirmation de l'acheteur. En cas de litige ultérieur, le coût de livraison est déjà décaissé. Acceptable si assumé, à décider explicitement. | `logistics/views.py:207` | SPEC-01 |
| R-12 | P1 | confirmé | Transitions de statut dispersées : `paid_escrow` (`collect.py`), `shipped` (vue logistique), `delivered`/`completed` (`order_lifecycle.py`). Statuts en chaînes littérales partout. Le statut `received` est déclaré mais mort. | `escrow/services/collect.py:43`, `logistics/views.py:140`, `escrow/models.py:22` | SPEC-01 |
| R-13 | P1 | suivi | `update_status` écrit `Order.status = "shipped"` sans verrou ni garde de statut source ; `assign` sans garde de statut — une commande terminée peut revenir en arrière. | `logistics/views.py:82,140` | SPEC-01 |
| R-14 | P1 | confirmé | `apply_verified_collect_result` passe la commande en `paid_escrow` sans vérifier son statut courant — deviendra un bug dès qu'une annulation existera (paiement tardif sur commande annulée). | `escrow/services/collect.py:41-45` | SPEC-01 |
| R-42 | P1 | confirmé | Une offre acceptée n'expire jamais et s'applique à **toute** commande future du même acheteur sur l'annonce (prix négocié réutilisable indéfiniment, y compris après changement de prix catalogue). | `escrow/serializers.py:84-87` | SPEC-01 |

## B. Reversements (vendeur, coursier)

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-15 | P0 | confirmé | Fenêtre de crash : `complete_and_release` commite `completed` **puis** appelle `release_escrow_funds` hors transaction. Si le process meurt entre les deux, aucune ligne de reversement n'existe ; la réconciliation ne relance que les lignes `failed` → **vendeur jamais payé, sans alerte**. | `escrow/services/order_lifecycle.py:112,128` | SPEC-02 |
| R-16 | P0 | confirmé | Même fenêtre pour le coursier : `pay_courier_for_delivery` appelé après la transaction de la vue. | `logistics/views.py:207` | SPEC-02 |
| R-19 | P0 | confirmé | Le canal (opérateur) du reversement est celui de la **collecte de l'acheteur**, appliqué au numéro du vendeur/coursier. Acheteur MTN + vendeur Orange = reversement en échec (ou mal routé), retenté à l'identique jusqu'à la borne. | `escrow/services/payouts.py:48,158` | SPEC-02 |
| R-11 | P1 | confirmé | Le paiement du coursier est orchestré par une **vue HTTP** de `logistics`, hors du service de cycle de vie — contourne l'esprit de la règle #3 (un seul chemin pour les mouvements de fonds). | `logistics/views.py:207` | SPEC-02 |
| R-17 | P1 | confirmé | Pour les reversements, l'appel fournisseur précède l'écriture en base (ordre inverse de la collecte depuis PR 8) : un crash après l'appel laisse un virement réel non tracé. NotchPay ne reçoit pas la clé d'idempotence (pas de protection côté fournisseur). | `escrow/services/payouts.py:60-87`, `providers/notchpay.py:107` | SPEC-02 |
| R-18 | P1 | suivi | `release_escrow_funds` vérifie puis appelle : deux relances concurrentes peuvent déclencher deux appels fournisseur (une seule ligne enregistrée). | `escrow/services/payouts.py:23-32` | SPEC-02 |
| R-20 | P1 | confirmé | Le numéro de reversement est le numéro d'inscription : jamais vérifié à l'inscription (cf. R-49), non modifiable (cf. R-51), pas de notion de « compte de paiement » (opérateur + numéro). | `escrow/services/payouts.py:63`, `users/serializers.py` | SPEC-02 |
| R-21 | P1 | suivi | Un reversement marqué `failed` **par le fournisseur** garde sa clé d'idempotence → jamais relancé ; aucune action « relancer » dans l'admin (seul le shell). | `escrow/tasks.py::_reinitiate_failed` (filtre `external_ref__isnull=True`) | SPEC-02 |
| R-22 | P1 | confirmé | Aucune alerte : les cas « intervention manuelle requise » ne produisent qu'un log `ERROR` que personne ne lit (pas de Sentry, cf. R-78). | `escrow/tasks.py` | SPEC-02 |

## C. Encaissement et webhooks

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-23 | P0 | confirmé | `_resolve_stale_pending` clôture la collecte en `failed` si le fournisseur est **injoignable**, sans confirmation — contredit sa propre docstring. Un paiement réellement réussi devient `failed`, son webhook tardif est ignoré (`status != "pending"`), la réconciliation ne le voit plus, l'acheteur repaie. | `escrow/views.py:108-118` | SPEC-03 |
| R-24 | P0 | confirmé | Vérification de signature des webhooks **fail-open** : secret vide ⇒ toute requête acceptée. Rien n'empêche la prod de tourner sans secret. | `escrow/views.py:388,414` | SPEC-03 |
| R-26 | P0 | confirmé | Couplage paiement ↔ dispatch : `apply_verified_collect_result` → `on_order_paid` → `create_delivery_for_order` → `notify_nearby_couriers` (`group_send` Redis) **dans** la transaction du webhook. Redis indisponible ⇒ exception ⇒ rollback ⇒ paiement encaissé par le fournisseur mais non crédité. | `escrow/services/collect.py:45`, `escrow/services/delivery_hooks.py:28`, `logistics/services.py` | SPEC-03 |
| R-25 | P1 | confirmé | Le webhook KPay (fournisseur **principal**) n'a pas de `location` nginx dédiée : il tombe dans `api_zone` (120 r/min, burst 50), alors que seul `/api/mobile-money-webhook/` (NotchPay) est traité à part. | `nginx/nginx.conf:115` | SPEC-03 |
| R-27 | P1 | confirmé | Le montant/devise confirmés par le fournisseur ne sont jamais comparés à `total_amount`/XAF avant de créditer. | `escrow/services/collect.py` | SPEC-03 |
| R-28 | P2 | confirmé | `int(amount)` tronque les montants envoyés aux fournisseurs ; `total_amount` n'est pas arrondi à l'entier alors que le XAF n'a pas de sous-unité (3 % de commission ⇒ centimes). | `providers/kpay.py:93,149`, `providers/notchpay.py:73,114`, `escrow/serializers.py` | SPEC-03 |
| R-65 | P2 | confirmé | `escrow/views.py` (435 lignes) porte l'orchestration de la collecte (réservation, reprise, résolution des sessions périmées) : c'est du service. | `escrow/views.py:40-300` | SPEC-03 |
| R-29 | P3 | suivi | Payload transitoire (`payment_flow`/`checkout_url` vides) lisible entre réservation et retour fournisseur (point résiduel PR 8). | `escrow/views.py` | SPEC-03 |

## D. Intégrité des données et autorisations

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-03 | P0 | suivi, confirmé (test) | **Détournement du reversement** (reproduit : `PATCH` de l'acheteur sur une commande `paid_escrow` ⇒ 200, vendeur bénéficiaire remplacé) : `OrderViewSet` expose l'update (`UpdateModelMixin`) et `listing` n'est pas en lecture seule. Un acheteur (ou vendeur) peut `PATCH {"listing": <annonce de son second compte>}` ⇒ le reversement part vers ce compte. Aucune permission objet sur l'update. | `escrow/views.py:133`, `escrow/serializers.py:26-36` | SPEC-04 |
| R-04 | P1 | confirmé (test) | `OrderSerializer.validate` lit `data["listing"]` : tout `PATCH` partiel sans `listing` lève `KeyError` ⇒ 500 (reproduit). | `escrow/serializers.py:52` | SPEC-04 |
| R-05 | P1 | confirmé | Destination GPS modifiable après paiement sans recalcul de `shipping_fee` ni mise à jour de la `Delivery`. | `escrow/serializers.py` | SPEC-04 |
| R-30 | P1 | confirmé (test) | `JobApplicationViewSet` : `update`/`partial_update`/`destroy` sous `IsAuthenticated` seul. Un recruteur peut modifier/supprimer les candidatures reçues (reproduit : `PATCH` message ⇒ 200, `DELETE` ⇒ 204). Viole la règle #4. | `jobs/views.py:82-85` | SPEC-04 |
| R-31 | P1 | confirmé | Un candidat peut changer le champ `job` de sa candidature après coup. | `jobs/serializers.py:65` | SPEC-04 |
| R-32 | P1 | confirmé (test) | `JobOfferSerializer` (`fields="__all__"`) laisse `company` modifiable : un recruteur vérifié rattache son offre à **n'importe quelle** entreprise et hérite de son nom (`to_representation`) et de son badge vérifié. | `jobs/serializers.py:22-23` | SPEC-04 |
| R-35 | P1 | confirmé (test) | Création de conversation sur **n'importe quelle** commande (`queryset=Order.objects.all()`) : un tiers peut ouvrir une conversation avec l'acheteur d'une commande qui n'est pas la sienne (fuite d'identifiant, harcèlement). | `chat/serializers.py:65`, `chat/views.py:42` | SPEC-04 |
| R-39 | P1 | confirmé (test) | Supprimer une annonce ayant des commandes ⇒ `ProtectedError` non capturée ⇒ 500. | `marketplace/views.py` (destroy), `escrow/models.py` (`PROTECT`) | SPEC-04 |
| R-33 | P2 | confirmé | `JobOffer.is_active` en lecture seule : un recruteur ne peut pas désactiver son offre (seulement la supprimer). | `jobs/serializers.py:23` | SPEC-04 |
| R-34 | P2 | confirmé | Un compte recruteur ne voit que les candidatures reçues, jamais les siennes (queryset exclusif). | `jobs/views.py:75-80` | SPEC-04 |
| R-36 | P2 | confirmé | `Conversation.get_or_create_for_listing` non atomique ⇒ doublons possibles en concurrence. | `chat/models.py` | SPEC-04 |
| R-40 | P2 | confirmé | Le queryset de `ListingViewSet` filtre `status="active"` pour **toutes** les actions : un vendeur ne peut ni voir ni modifier ses annonces vendues/archivées ; aucun endpoint d'archivage. | `marketplace/views.py:63` | SPEC-04 |
| R-41 | P2 | confirmé (test) | `unique_together(listing, buyer)` sur `Offer` : une seule négociation par acheteur et par annonce, à vie. Nouvelle offre après un refus ⇒ `IntegrityError` non capturée ⇒ 500 (reproduit). | `marketplace/models.py:144` | SPEC-04 |
| R-43 | P2 | confirmé (test) | `counter` sans `proposed_price` ⇒ `KeyError` ⇒ 500 ; un prix nul est accepté. | `marketplace/views.py:259` | SPEC-04 |
| R-44 | P2 | suivi | Durcissement admin déjà listé (vendeur d'annonce modifiable, Groupes/Jetons, `is_courier` auto-coché, `Delivery.courier` mis à NULL à la suppression du coursier). | `REFACTOR_PLAN.md` § admin | SPEC-04 |

## E. Authentification et compte

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-45 | P1 | confirmé | `NUM_PROXIES` non défini : DRF identifie le client par la **totalité** de `X-Forwarded-For` (contrôlé par le client, nginx y ajoute l'IP réelle) ⇒ throttling applicatif contournable en variant l'en-tête. | `back_sentaa/settings.py:225-240` | SPEC-05 |
| R-46 | P1 | à confirmer | Throttles par IP (`anon 100/day`, `otp 5/min`, nginx `auth_zone 10r/m`) alors que le login est **entièrement anonyme** et que les opérateurs mobiles pratiquent massivement le NAT partagé : quelques utilisateurs peuvent bloquer le login de tous ceux qui partagent la même IP publique. À mesurer en réel. | `back_sentaa/settings.py:236-238`, `nginx/nginx.conf` | SPEC-05 |
| R-47 | P1 | confirmé | Pas de limite d'envoi d'OTP **par numéro** (coût SMS, harcèlement d'un numéro). | `users/views.py`, `users/services/otpservice.py` | SPEC-05 |
| R-48 | P1 | confirmé | Pas de compteur d'échecs de vérification OTP **par identifiant** (seul le throttle IP, contournable via R-45). | `users/services/otpservice.py:56` | SPEC-05 |
| R-49 | P1 | confirmé | Le numéro de téléphone n'est **jamais vérifié** à l'inscription, alors qu'il sert de destination de reversement (R-20). | `users/views.py::RegisterView` | SPEC-05 |
| R-50 | P1 | confirmé (test) | L'OTP d'inscription part par **email**, champ facultatif : sans email, `str(None)` ⇒ email envoyé à l'adresse `"None"` (reproduit : 201, destinataire `["None"]`, compte créé). En prod (SMTP réel), selon le serveur : rejet ⇒ 502 après création du compte, ou rebond silencieux — dans les deux cas l'utilisateur ne reçoit aucun code. Le test existant mocke `generate_otp` et ne couvre pas ce cas. | `users/views.py:55` | SPEC-05 |
| R-51 | P2 | confirmé | Numéro de téléphone non modifiable (perte de SIM, changement d'opérateur ⇒ aucun recours). | `users/serializers.py` (`read_only_fields`) | SPEC-05 |
| R-52 | P1 | confirmé | Aucune suppression de compte (exigée par Google Play) ; de toute façon bloquée par les `PROTECT` sur les commandes ⇒ il faut une anonymisation. | `users/` | SPEC-05, SPEC-06 |
| R-53 | P2 | confirmé | WebSocket : JWT en query-string (journalisé par nginx dans les access logs) ; le middleware ne vérifie pas `is_active`. | `chat/middleware.py:31` | SPEC-05 |
| R-54 | P3 | confirmé | Email modifiable via `/me/` sans vérification (squat de l'email d'un tiers, qui ne pourra plus s'inscrire avec). | `users/serializers.py` | SPEC-05 |
| R-55 | P2 | décision | Twilio comme seul fournisseur SMS : coût et délivrabilité au Cameroun à évaluer face à un agrégateur local et/ou un OTP WhatsApp. | `users/services/smsservice.py` | SPEC-05 |

## F. Données personnelles et conformité

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-56 | P0 | confirmé | **CV publics** : nginx sert `/media/` sans authentification (`Cache-Control: public`) et les CV sont stockés sur le stockage par défaut (volume `media`) quand S3 n'est pas configuré. Données personnelles (CV, nom, téléphone) exposées. | `nginx/nginx.prod.conf:50`, `nginx/nginx.staging.conf:49`, `jobs/models.py` | SPEC-06 |
| R-57 | P1 | décision | Conformité à la loi camerounaise sur la protection des données personnelles (2024) : consentement, droit d'accès/suppression, durée de conservation — à valider avec un juriste. | — | SPEC-06 |
| R-58 | P1 | décision | Détention de fonds de tiers (escrow), même sur le compte marchand de l'agrégateur : question de réglementation (COBAC/BEAC) — à valider avec un juriste. Hors code. | — | SPEC-06 |
| R-59 | P1 | suivi | Question ouverte #5 : S3 réellement configuré en prod avec URLs signées ? | `REFACTOR_PLAN.md` | SPEC-06 |

## G. Économie et ledger

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-60 | P1 | décision | Commission prélevée **deux fois** : l'acheteur paie `prix + 3 %`, le vendeur reçoit `prix − 3 %` (soit 6 % au total). Voulu ? | `escrow/serializers.py` (`service_fee`), `escrow/services/payouts.py:34` | SPEC-07 |
| R-61 | P1 | confirmé | Frais des fournisseurs (encaissement et reversement) non modélisés : la marge réelle par commande est inconnue, et un reversement peut échouer si le solde marchand ne couvre pas les frais. | `escrow/` | SPEC-07 |
| R-62 | P1 | confirmé | Pas de ledger : `PaymentTransaction` sert à la fois de journal d'appels, de machine à états et de grand livre (3 types). Pas de soldes « fonds séquestrés », « dû vendeur », « dû coursier », « revenu plateforme ». `is_success` redondant avec `status`. | `escrow/models.py` | SPEC-07 |
| R-63 | P1 | confirmé | Pas de rapprochement quotidien solde fournisseur ↔ fonds séquestrés : un écart (bug, fraude, frais) reste invisible. | — | SPEC-07 |
| R-64 | P2 | décision | Barème de livraison à vol d'oiseau (500 XAF + 100 XAF/km) : ne reflète ni le trafic ni le réseau routier ; défaut sûr posé en PR 1, jamais tranché. | `escrow/serializers.py:15-16` | SPEC-07 |

## H. Performance, produit, qualité

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-66 | P2 | confirmé | N+1 : `ListingSerializer` (2 requêtes par annonce : `is_favorited`, `seller_completed_sales_count`), `OrderSerializer.get_listing_image` (1 par commande), `ConversationSerializer` (2 par conversation). | `marketplace/serializers.py`, `escrow/serializers.py`, `chat/serializers.py` | SPEC-09 |
| R-67 | P2 | confirmé | Recherche `icontains` sur titre + description sans index : ne tiendra pas à grande volumétrie (pas de `pg_trgm` ni full-text). | `marketplace/views.py` (`search_fields`) | SPEC-09 |
| R-68 | P2 | confirmé | `city` en texte libre (« Douala », « douala », « Dla ») ⇒ filtres fragmentés ; pas de référentiel ville/quartier. | `marketplace/models.py`, `jobs/models.py` | SPEC-09 |
| R-69 | P2 | confirmé | Pays bilingue, mais messages d'API en français en dur, sans `gettext` (seul `LANGUAGES` est déclaré). | tout le projet | SPEC-09 |
| R-70 | P2 | confirmé | `notify_nearby_couriers` charge **tous** les coursiers disponibles et calcule la distance en Python. | `logistics/services.py` | SPEC-09 |
| R-72 | P1 | confirmé | Aucune modération : pas de signalement d'annonce/utilisateur, pas de blocage, pas de file de modération (articles interdits, arnaques). | — | SPEC-09 |
| R-38 | P2 | confirmé | Chat WebSocket : corps de message de taille illimitée, aucun rate limit par utilisateur. | `chat/consumers.py` | SPEC-09 |
| R-37 | P2 | confirmé | Messages jamais marqués lus : `is_read`/`read_at` existent mais aucun endpoint ni événement WS ne les écrit (`unread_count` ne fait que croître). | `chat/` | SPEC-09 |
| R-73 | P3 | confirmé | Newsletter : boucle synchrone d'envois SMTP dans une seule tâche, sans idempotence par destinataire ; canal email peu pertinent pour une base inscrite par téléphone. | `notifications/tasks.py::send_weekly_newsletter` | SPEC-09 |
| R-71 | P3 | confirmé | Clés primaires incohérentes (UUID partout sauf `Delivery`, `ListingImage`, favoris) — `Delivery.id` auto-incrémenté est exposé dans l'API (énumérable). | `logistics/models.py` | SPEC-09 |
| R-74 | P3 | confirmé | `Delivery.confirmation_attempts` jamais réinitialisé (après un verrouillage, chaque nouvel essai faux reverrouille immédiatement). | `logistics/views.py` | SPEC-09 |
| R-75 | P2 | confirmé | Couverture déséquilibrée : escrow 86 tests, chat 8, jobs 8, marketplace 16. Les 4 tests WebSocket signalés en échec en PR 5 passent aujourd'hui (suite complète : 239 passed). | `*/tests.py` | SPEC-09 |

## I. Exploitation et plateforme

| ID | P | Statut | Constat | Où | Spec |
|---|---|---|---|---|---|
| R-77 | P0 | confirmé | **Aucune sauvegarde Postgres** trouvée dans le dépôt (ni `pg_dump`, ni PITR, ni script, ni doc de restauration). La base contient le journal financier. | `docker-compose.prod.yml`, `deploy/` | SPEC-08 |
| R-76 | P1 | confirmé | VPS unique pour prod **et** staging (point de défaillance unique ; un staging gourmand peut affamer la prod). | `deploy/README.md` | SPEC-08 |
| R-78 | P1 | confirmé | Pas de Sentry/APM ni d'alerting ; `HEALTHCHECK` du Dockerfile toutes les **3600 s** ; healthcheck = `GET /api/categories/` (touche la DB, pas Redis/Celery). | `Dockerfile:33` | SPEC-08 |
| R-79 | P1 | confirmé | Django 5.0 n'est plus maintenu (plus de correctifs de sécurité) ; Unfold bloqué en 0.90 à cause de lui. Cible : 5.2 LTS. | `requirements.txt` | SPEC-08 |
| R-80 | P2 | confirmé | Déploiement : `git reset --hard` + build **sur le VPS**, migrations au démarrage de `web`, aucun rollback, interruption pendant le rebuild. | `.github/workflows/deploy.yml`, `entrypoint.sh` | SPEC-08 |
| R-81 | P2 | confirmé | `requirements.txt` unique mélangeant outils de dev (black, ruff, pytest, pre_commit, flake8, isort, virtualenv) et prod ; `daphne` et `uvicorn` tous deux présents ; `psycopg2-binary` en prod ; gunicorn 21.2. | `requirements.txt` | SPEC-08 |
| R-82 | P3 | confirmé | Flower retombe sur `admin:changeme` si `FLOWER_PASSWORD` est absent (exposé en loopback seulement). | `docker-compose.prod.yml` | SPEC-08 |
| R-83 | P2 | confirmé | Ressources serrées : Postgres 512 Mo, worker Celery 384 Mo, Redis 256 Mo (broker + cache + channels sur la même instance). | `docker-compose.prod.yml` | SPEC-08 |
| R-84 | P3 | confirmé | `settings.py` : `SECRET_KEY` absent ⇒ pas d'échec au démarrage ; défauts `sentaaback.onrender.com` (`ALLOWED_HOSTS`, `BACKEND_PUBLIC_URL`) ; commentaires « Render » périmés ; en-tête « Django 6.0.2 » alors que le projet est en 5.0.14. | `back_sentaa/settings.py:32,38,345,393,456` | SPEC-08 |
| R-85 | P3 | confirmé | Documentation : `AUDIT_BACKEND.md` en double (racine versionnée + `docs/`) et périmé ; `README copy.md` résiduel. Tout `/docs` est ignoré par git (`.gitignore:42`) : la copie `docs/`, cette revue et les specs ne sont pas versionnées, alors que `CLAUDE.md` et `REFACTOR_PLAN.md` (versionnés) y renvoient. | racine, `.gitignore:42` | SPEC-08 |

---

## Index par spec

| Spec | Sujet | Remarques |
|---|---|---|
| [SPEC-01](specs/SPEC-01-cycle-de-vie-commande.md) | Cycle de vie de la commande et sorties d'escrow | R-01, R-02, R-06, R-07, R-08, R-09, R-10, R-12, R-13, R-14, R-42 |
| [SPEC-02](specs/SPEC-02-reversements.md) | Reversements fiables | R-11, R-15, R-16, R-17, R-18, R-19, R-20, R-21, R-22 |
| [SPEC-03](specs/SPEC-03-encaissement-webhooks.md) | Encaissement et webhooks | R-23, R-24, R-25, R-26, R-27, R-28, R-29, R-65 |
| [SPEC-04](specs/SPEC-04-integrite-autorisations.md) | Intégrité et autorisations | R-03, R-04, R-05, R-30 à R-36, R-39 à R-41, R-43, R-44 |
| [SPEC-05](specs/SPEC-05-authentification.md) | Authentification et compte | R-45 à R-55 |
| [SPEC-06](specs/SPEC-06-donnees-personnelles.md) | Données personnelles et conformité | R-52, R-56 à R-59 |
| [SPEC-07](specs/SPEC-07-ledger-economie.md) | Ledger et économie | R-60 à R-64 |
| [SPEC-08](specs/SPEC-08-exploitation.md) | Exploitation et plateforme | R-76 à R-85 |
| [SPEC-09](specs/SPEC-09-performance-produit.md) | Performance, produit, qualité | R-37, R-38, R-66 à R-75 |

Ordre d'exécution recommandé : voir [specs/README.md](specs/README.md).
