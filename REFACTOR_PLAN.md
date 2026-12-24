# Plan de refactor — Sentaa backend

Source : `docs/AUDIT_BACKEND.md`. Verdict : refactor progressif (pas de
réécriture), seul le noyau escrow était structurellement à repenser (fait en
PR 3).

Règle : ne pas commencer une PR tant que la précédente n'est pas cochée et
que `pytest` n'est pas vert. Ce fichier est mis à jour par Claude et par le
développeur au fil de l'avancement.

## PR 1 — Verrous de sécurité rapides
Statut : ☑ terminé
- [x] Permission objet sur les annonces (IDOR)
- [x] Retrait du DELETE sur `OrderViewSet`
- [x] `shipping_fee` calculé côté serveur
- [x] Validation MIME + taille sur les CV

## PR 2 — Journal financier protégé
Statut : ☑ terminé
- [x] `on_delete=PROTECT` sur `PaymentTransaction.order`
- [x] `idempotency_key` ajoutée
- Décision : test `test_initiate_payment_creates_pending_transaction`
  (`channel="cm.mtn"` périmé) aligné sur `mtn`, hors scope strict mais
  nécessaire pour que `pytest` passe — validé.

## PR 3 — Service de cycle de vie (cœur du refactor)
Statut : ☑ terminé
- [x] Statut `DELIVERED` ajouté
- [x] `OrderLifecycleService` créé, atomique + idempotent
- [x] `confirm_reception` / `confirm_delivery` pointent vers le service
- [x] Revue passée par le subagent `escrow-reviewer` — **APPROUVÉ**
- [x] Décision prise sur la fusion des 2 endpoints de clôture : **flux en
      deux étapes séquentielles, endpoints conservés séparés**, convergeant
      vers `OrderLifecycleService`. Un seul chemin (`complete_and_release`)
      libère les fonds.

Points trackés hors scope (issus de la revue `escrow-reviewer`) :
- **B — idempotence du payout coursier non couverte** (`pay_courier_for_delivery`).
  → repris en **PR 5**.
- Rappel de réception ciblant `shipped` au lieu de `delivered` → **corrigé en
  PR 4** (régression introduite par PR 3, traitée en priorité).
- `pytest.ini` sans `python_files` (suite jamais collectée par un `pytest`
  nu) → **corrigé hors PR formelle, avant PR 4**.

## PR 4 — Nettoyage & CI
Statut : ☑ terminé (2026-08-23) — `pytest` nu (sans cibler de fichiers) = **93 passed, 0
failed** ; `ruff check .` clean ; `black --check .` clean ; `manage.py check` OK.

- [x] CI bloquante sur tests + lint (job `test` avec postgres+redis,
      `build`/`deploy` en `needs: test`)
- [x] Dépendances épinglées (celery, channels, channels-redis, flower,
      requests, twilio, ruff==0.11.7)
- [x] `pytest.ini` corrigé (`python_files` ajouté, 93 tests collectés)
- [x] Rappel de réception aligné sur `delivered`
- [x] Test SMS-502 recadré (test périmé réécrit, pas de bug code)
- [x] Code mort paiement supprimé (`providers/`, `webhook_handlers.py`,
      `kpay_client`, `moneyfusion_client`) — plus aucune trace, `ruff check`
      clean, `manage.py check` OK
- [x] **TalentProfile supprimé** — modèle (`jobs/models.py`), serializer
      `TalentProfileSerializer` (`jobs/serializers.py`, aucun usage vue/url),
      migration de suppression `jobs/migrations/0004_delete_talentprofile.py`.
      Aucune trace résiduelle (pas de référence admin). `ruff`/`black` clean.
- [x] **render.yaml supprimé** (`git rm`) — VPS est la cible réelle.
      NB : `settings.py` garde encore `sentaaback.onrender.com` comme *fallback*
      par défaut d'`ALLOWED_HOSTS` (surchargé par l'env en prod) — inerte, non
      retiré ici (WIP settings dév) ; à nettoyer séparément si voulu.
- [x] **black aligné sur 26.x** — `.pre-commit-config.yaml` `rev: 23.1.0 → 26.1.0`,
      `black .` a reformaté 20 fichiers (le dépôt était black-23), `black --check .`
      clean. Aucun test cassé (formatage seul).
- [x] **Isolation Cloudinary — vraie cause trouvée et corrigée.** Ce n'était PAS
      `cloudinary.config()` (instrumenté : config OK, `public_id` bien stocké) mais
      la **non-inscription des récepteurs `post_delete`** : `companies/apps.py` et
      `marketplace/apps.py` avaient `ready(): pass` (avec un `# noqa: F401` trompeur,
      import perdu) → en **prod aussi**, supprimer un profil/annonce ne nettoyait
      **jamais** Cloudinary. Corrigé : `ready()` importe désormais `signals` (comme
      `users/apps.py`). Les 2 tests passent en isolation absolue → n'importe quel ordre.
      Ajouté en plus, comme demandé (hygiène) : fixture `autouse` `_isolate_cloudinary_config`
      (conftest.py) qui restaure le singleton `cloudinary.config()` après chaque test.
- [x] **`jobs::test_apply_to_job` débloqué** — c'était bien l'env local
      (`media/cvs/2026/08` créé root:root par Docker → PermissionError). Corrigé
      proprement côté **test-infra, pas code applicatif** : fixture `autouse`
      `_isolate_media_root` (conftest.py) redirige `MEDIA_ROOT` vers un tmp par test
      (suite hermétique, ne pollue plus le `media/` du dépôt).
- [x] `pytest` nu 100 % vert vérifié (93 passed) — case cochée en conséquence.

## PR 5 — Réconciliation & sécurité paiement
Statut : ☑ terminé (2026-08-23) — `pytest escrow/` = **26 passed** ; `ruff check` clean ;
`black --check` clean. Revue `escrow-reviewer` : **APPROUVÉ** (aucun point bloquant).
Commande : `/refactor-pr5-payment-safety`

- [x] **Réconciliation des reversements `pending`/`failed`** (BLOQUANT #12). Nouveau
      `escrow/tasks.py::reconcile_pending_payouts` (tâche Celery, beat `*/15`) :
      - `pending` avec référence → interroge `/transfers/{ref}` via le nouveau
        `NotchPayClient.verify_transfer` (endpoint distinct de `verify_payment`/`/payments`)
        et met le statut à jour (`successful`/`failed`), sous `select_for_update` + re-lecture
        (idempotent, pas de double effet).
      - `failed` jamais initiés (fail-soft : ni ref ni clé) → re-tentés de façon **idempotente**
        (via `release_escrow_funds`/`pay_courier_for_delivery`, no-op si la clé existe déjà) et
        **bornée** (arrêt + log `ERROR` après `PAYOUT_RECONCILIATION_MAX_ATTEMPTS`, pas de retry
        infini silencieux). Bornage couvert par test pour les deux branches.
      - Champ `PaymentTransaction.reconciliation_attempts` ajouté (migration
        `0011_paymenttransaction_reconciliation_attempts`).
- [x] **Idempotence du payout coursier** (point B tracké en PR 3). `pay_courier_for_delivery`
      pose désormais `idempotency_key = courier_payout:{delivery.id}` (contrainte unique en base
      = garde-fou dur, pas seulement garde applicative ; savepoint + `IntegrityError` pour le cas
      concurrent). Clé calculée **en interne** (l'appelant `logistics.confirm_delivery` reste hors
      scope, non modifié). Même soin qu'en PR 3 sur l'échec : un virement réellement échoué ne
      consomme PAS la clé (ligne `failed` sans clé → réconciliation peut re-tenter).
- [x] **Vérification de signature du webhook NotchPay** (MAJEUR #8). NotchPay **expose** bien un
      mécanisme : HMAC-SHA256 du corps brut, en-tête `x-notch-signature`, secret « webhook hash »
      du dashboard. Implémenté dans `MobileMoneyWebhookView._signature_ok`, vérifié **avant** tout
      traitement/appel sortant. **Nuance documentée** : la vérification n'est active que si
      `NOTCHPAY_WEBHOOK_HASH` est configuré ; sans secret (dev/tests, ou instance sans hash), on
      retombe sur la mitigation déjà en place (re-vérification du statut via l'API NotchPay, qui
      rend un succès impossible à forger). C'est un choix de config, pas une limite du fournisseur.

Wiring hors liste de fichiers stricte (nécessaire aux livrables ci-dessus, signalé par
transparence) :
- `back_sentaa/settings.py` : entrée beat `reconcile-pending-payouts`, seuils
  `PAYOUT_RECONCILIATION_MINUTES`/`_MAX_ATTEMPTS`, et `NOTCHPAY_WEBHOOK_HASH` (un secret Django
  est requis pour que la signature soit testable via `override_settings`).
- `.env.example` : documentation de `NOTCHPAY_WEBHOOK_HASH` et des deux seuils de réconciliation.
- ⚠️ Migration `0011` non appliquée automatiquement (`migrate` en `ask`) — à lancer :
  `python manage.py migrate escrow`.

NB tests : 4 tests WebSocket/Channels (`chat`, `logistics::CourierDispatchTests`) échouent dans
cet environnement sur `SynchronousOnlyOperation` (accès DB en contexte async) — **pré-existant**,
vérifié identique sur le code d'origine (git stash), sans lien avec PR 5 (aucun fichier touché).

## PR 6 — Authentification durcie
Statut : ☑ terminé (2026-08-23) — `pytest users/` = **28 passed** ;
`ruff check` + `black --check` clean ; `makemigrations --check` = no changes.
Commande : `/refactor-pr6-auth-hardening`
- [x] Refresh token branché (`TokenRefreshView` sur `token/refresh/` +
      `SIMPLE_JWT` configuré : access 30 min, refresh 7 j, rotation +
      blacklist après rotation)
- [x] Logout / révocation via blacklist (`LogoutView` sur `logout/`,
      `token_blacklist` ajouté à `INSTALLED_APPS`)
- [x] `is_available` non modifiable par un non-coursier (MINEUR #16) —
      `UserSerializer.validate_is_available` rejette (400) si `is_courier` faux
- [x] Fin de l'énumération de comptes sur `otp-request` (MINEUR #15) —
      réponse 200 générique identique compte existant/inexistant
- [x] OTP généré via `secrets.randbelow` plutôt que `random.randint` (MINEUR
      #13), cohérent avec `logistics/models.py`

Note de scope : task 2 impose l'ajout de `rest_framework_simplejwt.token_blacklist`
à `INSTALLED_APPS` — modification de `settings.py` hors du seul bloc `SIMPLE_JWT`,
mais explicitement requise par la commande. Aucune migration à générer :
`token_blacklist` embarque les siennes (appliquées par `migrate`).

## PR 7 — Intégration KPay & architecture multi-provider
Statut : ☑ terminé (2026-09-02) — `pytest` nu = **180 passed** ; `ruff check .` clean ;
`black --check` clean (fichiers touchés) ; `manage.py makemigrations --check` = no changes ;
revue `escrow-reviewer` demandée sur ce diff (voir verdict avant de cocher définitivement en
CI/déploiement).

Demande directe du développeur (hors cycle `/refactor-prX`, pas de commande dédiée) : les
webhooks NotchPay en prod étaient peu fiables (voir commits `cc52484`/`1abd301`, forme du
payload webhook corrigée mais tests jamais réalignés — 4 tests `escrow/tests.py` étaient
rouges avant cette PR, corrigés ici) ; KPay (https://kpay.site/documentation) devient
l'intégrateur **principal**, NotchPay est conservé comme fournisseur secondaire, sous une
véritable architecture multi-provider (ce que PR 4 avait tranché en sens inverse en
supprimant le code mort `providers/`/`kpay_client`/`moneyfusion_client` — voir question 1
ci-dessous, rouverte).

- [x] **`escrow/services/providers/`** : interface commune `PaymentProviderClient` (ABC),
      résultat normalisé `ProviderResult` (statuts `pending`/`successful`/`failed`, alignés
      sur `PaymentTransaction.STATUS_CHOICES`), exception commune `PaymentProviderError`.
      `NotchPayClient` déplacé depuis `escrow/services/notchpay_client.py` (comportement HTTP
      inchangé, seule la sortie est désormais normalisée). Nouveau `KPayClient` (auth
      `X-API-Key`/`X-Secret-Key`, `/api/v1/payments/init`+`/{id}`,
      `/api/v1/payments/withdraw`+`/{id}`, mapping canal `mtn`/`orange` →
      `MTN_MOMO_CMR`/`ORANGE_CMR` — Sentaa n'opère qu'au Cameroun).
- [x] **Sélection par variable d'env** : `PAYMENT_PROVIDER` (`settings.py`, défaut `"kpay"`),
      factory `get_payment_client(provider_name=None)`. `escrow/views.py`
      (`initiate_payment`), `escrow/services/payouts.py` (`release_escrow_funds`,
      `pay_courier_for_delivery`) l'utilisent désormais au lieu d'instancier `NotchPayClient()`
      en dur.
- [x] **`PaymentTransaction.provider` enfin peuplé** (le champ existait déjà, choix
      `notchpay`/`kpay`/`moneyfusion`, mais n'était jamais écrit) — chaque transaction garde
      le fournisseur qui l'a réellement traitée. Ajouté à `escrow/admin.py`
      (list_display/list_filter).
- [x] **Réconciliation provider-aware** (`escrow/tasks.py::_reconcile_pending`) :
      `get_payment_client(txn.provider or None)` appelé PAR TRANSACTION dans la boucle (pas un
      seul client partagé pour tout le batch) — sinon changer `PAYMENT_PROVIDER` casserait la
      réconciliation des reversements déjà en cours chez l'ancien fournisseur (interrogerait
      l'API KPay avec une référence NotchPay, ou l'inverse). Ligne `provider=""` (legacy,
      avant peuplement du champ) retombe sur le fournisseur actif. Testé explicitement
      (`PaymentReconciliationMultiProviderTests`).
- [x] **Webhook KPay** (`/kpay-webhook/`, `KPayWebhookView`) : signature HMAC-SHA256
      (`X-KPAY-Signature` / `KPAY_WEBHOOK_SECRET`, même politique de repli que NotchPay si
      secret absent). Ne traite que les événements `payment.*` — les événements `payout.*`/
      `refund.*` (KPay en envoie, contrairement à NotchPay) ne sont **pas** consommés ici,
      volontairement : la convergence de statut des reversements reste assurée exclusivement
      par la réconciliation Celery (`escrow/tasks.py`), pour ne pas dupliquer le chemin
      d'écriture des statuts de payout. **Suivi possible** si la latence de 15 min de la
      réconciliation devient un problème produit : consommer aussi `payout.completed/failed`
      côté webhook, en le faisant converger vers le même code que la réconciliation (jamais un
      second chemin distinct).
- [x] **`_CollectWebhookView`** : base commune factorisant la clôture webhook (re-vérification
      du statut auprès du fournisseur, puis transition `paid_escrow`) entre
      `MobileMoneyWebhookView` (NotchPay) et `KPayWebhookView` — un seul endroit écrit cette
      transition depuis un webhook, quel que soit le fournisseur. Chaque vue instancie
      **explicitement** son propre client (`NotchPayClient()`/`KPayClient()`), jamais via
      `get_payment_client()` : un webhook est par construction propre à UN fournisseur (URL de
      callback configurée côté dashboard fournisseur), indépendamment de `PAYMENT_PROVIDER`.
- [x] **Idempotence KPay en plus de la contrainte unique existante (règle #2)** :
      `initialize_transfer` reçoit désormais la clé d'idempotence Senta'a
      (`release:{order.id}`/`courier_payout:{delivery.id}`) et la transmet en `externalId` à
      KPay quand elle est fournie (`NotchPayClient` accepte le même paramètre mais ne l'utilise
      pas encore côté payload — comportement NotchPay volontairement inchangé, hors scope).
- [x] **Faille croisée entre fournisseurs corrigée** (trouvée par la revue `escrow-reviewer`
      sur ce diff). `_CollectWebhookView._process` rejette désormais (log + 200 idempotent,
      sans appeler le fournisseur) tout webhook dont `txn.provider` est renseigné et diffère
      du fournisseur de l'endpoint appelé (`client.name`) — sans ce garde-fou, une référence
      provider valide chez KPay pouvait cibler une transaction traitée par NotchPay (et
      inversement). `txn.provider` vide (lignes créées avant l'ajout du champ) ne bloque pas.
      Testé (`test_webhook_ignores_transaction_owned_by_another_provider`, sur les deux
      endpoints).
- [x] **Faille de rejeu inter-transactions corrigée** (même revue, point plus sérieux —
      voir l'ancienne section "⚠️ non corrigée" ci-dessous, résolue depuis). Le vrai problème :
      `_process` faisait confiance à `provider_reference` tel que fourni PAR LE CORPS de la
      requête webhook (payload non authentifié fonctionnellement, endpoint `AllowAny`), sans
      jamais vérifier qu'il correspondait à la transaction visée par `reference` — un
      attaquant pouvait rejouer le `provider_reference` d'un paiement RÉEL et complété chez
      lui (même minime, même sur une autre commande — potentiellement la sienne, pas besoin de
      cibler un tiers) contre le `reference` d'une commande bien plus chère, jamais payée, et
      la faire créditer `paid_escrow`. Piste initialement envisagée (comparer le champ que
      le fournisseur associe lui-même à `provider_reference` dans sa réponse `verify_payment`)
      abandonnée : deux sources sur le format exact de la réponse NotchPay se contredisaient,
      et un mauvais nom de champ aurait rejeté silencieusement tous les paiements réels.
      **Solution retenue (bien plus robuste, suggérée par le développeur)** : stocker
      `provider_reference` (celle attribuée par le fournisseur À LA CRÉATION du paiement,
      `initiate_payment` — déjà extraite par les clients mais jusqu'ici jamais persistée,
      champ `PaymentTransaction.provider_reference` existant mais mort) puis, dans `_process`,
      comparer AVANT tout appel réseau le `provider_reference` reçu dans le webhook à celui
      stocké à la création. Ne dépend d'aucune connaissance du format de réponse d'un
      fournisseur tiers — uniquement de données que Senta'a contrôle. Vide (transactions
      créées avant ce correctif) ne bloque pas, la re-vérification live reste alors la seule
      mitigation. Testé (`test_webhook_rejects_replayed_provider_reference` +
      `test_webhook_accepts_matching_provider_reference`, sur les deux endpoints).
- [x] **Réponse `initiate_payment` réduite** (à l'origine de la découverte du point
      ci-dessus) : ne renvoie plus `result.raw` (objet brut du fournisseur, pouvait exposer
      des identifiants internes) au frontend — seulement `reference`, `status`, `payment_flow`
      et `checkout_url` quand il existe.
- [x] **`payment_flow` explicite** (suite à une question directe du développeur : "comment le
      front va savoir qu'il faut ouvrir un lien ou gérer l'USSD ?"). Avec deux fournisseurs
      aux comportements différents (NotchPay : toujours une page hébergée puisqu'aucun canal
      n'est envoyé dans le payload de création ; KPay : toujours un push USSD direct puisque
      le canal est toujours fourni), deviner le flux à partir de la seule présence de
      `checkout_url` aurait été implicite et fragile face à un futur 3e mode. Ajout de
      `ProviderResult.payment_flow` (`FLOW_REDIRECT`/`FLOW_USSD`,
      `escrow/services/providers/base.py`), toujours présent dans la réponse
      `initiate_payment` — c'est ce champ que le frontend doit tester, jamais la présence de
      `checkout_url`. Champ NotchPay confirmé par le développeur : `transaction
      .authorization_url` (pas `checkout_url` comme supposé initialement — corrigé dans
      `notchpay.py`).
- [x] **Bug webhook NotchPay corrigé dans les tests** (pas dans le code métier, déjà bon sur
      `dev`) : 4 tests (`test_webhook_marks_order_paid_on_success`,
      `test_webhook_ignores_unconfirmed_status`, `test_webhook_is_idempotent_on_duplicate_calls`,
      `test_webhook_accepts_valid_signature`) postaient un payload à plat
      (`{"reference": ...}`) alors que la vue (corrigée par `cc52484`/`1abd301`, avant cette
      PR) attend la forme réelle NotchPay, imbriquée sous `"data"`. Réalignés sur la vraie
      forme du payload.

Fichiers touchés hors du périmètre `escrow/services/providers/` (nécessaires, signalés par
transparence) : `escrow/views.py`, `escrow/urls.py`, `escrow/services/payouts.py`,
`escrow/tasks.py`, `escrow/admin.py`, `back_sentaa/settings.py`, `.env.example`,
`escrow/tests.py`, `logistics/tests.py` (patch targets déplacés vers
`escrow.services.providers.notchpay.NotchPayClient`, mocks renvoyant désormais des
`ProviderResult` au lieu de dicts bruts — contrat normalisé — `@override_settings
(PAYMENT_PROVIDER="notchpay")` ajouté aux classes historiques pour rester des tests de
régression NotchPay explicites).

Non fait, volontairement hors scope :
- `MoneyFusionClient` (3e choix déjà présent dans `PaymentTransaction.PROVIDERS`) : pas
  demandé, pas implémenté — le choix `"moneyfusion"` reste un slot inutilisé.
- Reformatage du numéro de téléphone par fournisseur (KPay documente `"237653456789"` sans
  `+` ; le code existant passe `phone_number`/`str(user.phone_number)` tel quel, sans
  transformation, y compris pour NotchPay déjà en prod) — non touché, comportement identique
  à l'existant.

**Revue de suivi (`escrow-reviewer`) sur ce correctif de rejeu : APPROUVÉ.** Vérifié
spécifiquement : le garde-fou ferme bien le scénario décrit (aucun contournement trouvé, y
compris via une tentative d'auto-initiation sur la commande cible — bloquée en amont par la
permission objet existante) ; il est bien placé avant tout appel réseau ; les tests ajoutés
échoueraient effectivement sans le correctif (vérifié) ; aucun usage existant du repo ne
dépend de l'ancienne forme de réponse `initiate_payment`. Point mineur relevé et corrigé dans
la foulée : `initiate_payment` loggue désormais un `warning` explicite quand la réponse
fournisseur ne contient pas de `provider_reference` (dégradation silencieuse du garde-fou
sinon, pour cette transaction précise) — testé
(`test_initiate_payment_logs_warning_when_provider_reference_missing`).

### Mode GATEWAY KPay (page hébergée avec choix cartes/PayPal)

Demande directe du développeur : le frontend doit pouvoir choisir, même quand KPay est le
fournisseur actif, un paiement par page hébergée (mode GATEWAY KPay) plutôt que le push USSD
direct — pour que les cartes bancaires (Visa/Mastercard) et PayPal apparaissent en plus des
choix Mobile Money, comme documenté sur https://kpay.site/documentation/cartes-paypal.

- [x] `InitiatePaymentSerializer` : `phone_number`/`channel` deviennent optionnels — fournis
      ensemble → paiement direct (push USSD chez KPay) ; omis ensemble → mode page hébergée,
      `return_url` devient alors obligatoire (fournie par le **frontend**, décision explicite
      du développeur : deep link app ou page web, propre à son schéma — pas d'URL fixe
      côté backend). Combinaison partielle (l'un sans l'autre) rejetée (400).
- [x] `KPayClient.initialize_payment` : `channel` fourni → mode USSD inchangé (`provider` +
      `phoneNumber`) ; `channel` absent → mode GATEWAY (`returnUrl`/`cancelUrl` à la place,
      garde-fou `KPayError` si `return_url` manquant — défense en profondeur, la validation
      normale se fait dans le serializer). Réponse GATEWAY : `gatewayUrl` repris comme
      `checkout_url` (nom de champ confirmé via https://kpay.site/documentation/paiements et
      /cartes-paypal, cohérents entre eux).
- [x] `NotchPayClient.initialize_payment` : accepte les mêmes paramètres pour la conformité
      d'interface (toujours ignorés — un seul mode, déjà page hébergée) ; `phone` devient
      optionnel côté payload (`customer` omis si absent, au lieu d'envoyer une valeur nulle
      non vérifiée).
- [x] **Repli de canal pour le reversement** (bug trouvé en creusant cette fonctionnalité,
      pas signalé par le développeur) : `release_escrow_funds`/`pay_courier_for_delivery`
      (`escrow/services/payouts.py`) réutilisaient `last_collect.channel` tel quel pour le
      reversement — un `channel` vide (collecte par carte/PayPal, sans opérateur Mobile Money)
      aurait fait échouer *indéfiniment* le reversement chez KPay (`KeyError` →
      `KPayError` à chaque tentative de réconciliation, jamais résolu). Repli sur le même
      défaut que l'absence totale de collecte (`PaymentTransaction.CHANNELS[0][0]`) — un choix
      arbitraire assumé (aucun moyen fiable de connaître l'opérateur réel du vendeur pour un
      acheteur ayant payé par carte), documenté en code ; rejoint le circuit existant de
      reversements bornés + intervention manuelle en cas d'échec, pas une nouvelle classe de
      bug. Testé (`test_release_escrow_funds_falls_back_when_collect_channel_blank`,
      `test_pay_courier_falls_back_when_collect_channel_blank`).
- [x] `ProviderResult`/réponse `initiate_payment` : nouveau champ `payment_flow`
      (`FLOW_REDIRECT`/`FLOW_USSD`) déjà couvert plus haut, réutilisé ici pour le mode GATEWAY.

Non fait, volontairement hors scope : NotchPay n'a pas de second mode dans ce repo (toujours
page hébergée) — aucune tentative de lui ajouter un mode direct/USSD, non demandé.

## PR 8 — Idempotence des collectes (reprise de paiement)
Statut : ☑ terminé (2026-09-03) — `pytest` nu = **210 passed** ; `ruff check .` clean ;
`black --check .` clean (fichiers touchés) ; `manage.py makemigrations --check --dry-run` = no
changes. Revue `escrow-reviewer` (2 passages) : **APPROUVÉ**, aucun point bloquant.

Origine : question directe du développeur (hors cycle `/refactor-prX`, pas de commande
dédiée) en observant que l'idempotence de `PaymentTransaction` (`idempotency_key`, PR 2/PR 3)
ne couvre que les **sorties** de fonds (`release`, `courier_payout`) — jamais la collecte
(paiement acheteur). Rien n'empêchait `initiate_payment` d'être rappelé plusieurs fois pour la
même commande (retry frontend, double-clic, utilisateur qui a perdu le fil d'un paiement déjà
commencé et revient le reprendre) : chaque appel ouvrait une nouvelle session fournisseur et
créait une nouvelle `PaymentTransaction` `collect` `pending`, sans jamais réutiliser ni clôturer
les précédentes. Aucune reprise possible, transactions `pending` orphelines jamais réconciliées
(`reconcile_pending_payouts` ne couvrait que `withdraw`/`courier_payout`), et un risque latent
de double crédit si deux sessions concurrentes étaient toutes deux menées à terme côté
acheteur.

- [x] **Contrainte unique partielle** `unique_pending_collect_per_order`
      (`escrow/models.py`, migration `0012`) : au plus une collecte `pending` à la fois par
      commande, garde-fou DUR (règle #2, `.claude/rules/escrow-core.md`), pas une simple garde
      applicative. Index partiel (condition sur `status="pending"` ET
      `transaction_type="collect"`) plutôt qu'une `idempotency_key` fixe comme `release:
      {order.id}` : contrairement à un release, une collecte doit pouvoir être retentée une
      fois l'ancienne résolue (`successful`/`failed`) — le slot se libère alors
      automatiquement. Testé (`test_unique_pending_collect_constraint_rejects_duplicate`).
- [x] **`initiate_payment` réécrit** (`escrow/views.py`) :
      - Reprise : une collecte `pending` récente (< `COLLECT_RECONCILIATION_MINUTES`) est
        renvoyée telle quelle plutôt que d'en ouvrir une seconde.
      - Slot réservé **avant** tout appel fournisseur (`_reserve_collect_slot`, INSERT en
        savepoint + `except IntegrityError`), puis complété (`provider`/`provider_reference`/
        `payment_flow`/`checkout_url`) une fois l'appel résolu — **pas** l'inverse. Correctif
        trouvé par `escrow-reviewer` sur la 1ère version de cette PR : appeler le fournisseur
        avant de réserver le slot laissait deux requêtes concurrentes déclencher chacune un
        VRAI appel fournisseur (ex. deux push USSD au même acheteur) avant que la contrainte
        ne tranche seulement l'écriture — la session perdante, jamais persistée, devenait un
        paiement fantôme si l'acheteur la complétait quand même (webhook sans transaction à
        créditer). Sur échec fournisseur, la ligne réservée est explicitement clôturée
        `failed` (sinon invisible à la réconciliation, qui exclut les lignes sans
        `provider_reference`).
      - Une collecte `pending` expirée localement est **revérifiée auprès du fournisseur**
        avant d'être clôturée (`_resolve_stale_pending`), jamais présumée `failed` sans
        confirmation — 2e correctif `escrow-reviewer` : les webhooks NotchPay sont documentés
        peu fiables en prod (PR 7) ; déclarer `failed` un paiement en réalité réussi aurait
        fait ignorer silencieusement le webhook tardif correspondant. Trois issues gérées :
        `successful` (commande créditée, pas de nouvelle session), `pending` (réutilisée),
        `failed` (slot libéré).
      - Bug latent corrigé au passage : `reference` était générée via
        `int(timezone.now().timestamp())` (précision à la seconde) — deux appels à
        `initiate_payment` pour la même commande dans la même seconde généraient la même
        `reference`, en collision sur `PaymentTransaction.external_ref` (unique). Révélé en
        écrivant le test de remplacement d'une pending expirée. Remplacé par un suffixe
        `uuid4`.
- [x] **`escrow/services/collect.py`** (nouveau) : `apply_verified_collect_result(txn,
      verified)` factorise la transition `pending -> successful/failed` (+ `paid_escrow` sur
      succès) — point d'entrée unique partagé par `_CollectWebhookView._process` **et** la
      nouvelle tâche de réconciliation, pour ne jamais dupliquer cette logique (même principe
      que la règle #3 de `.claude/rules/escrow-core.md`, appliqué ici à `paid_escrow` plutôt
      qu'à la clôture de commande).
- [x] **`GET /orders/{id}/pending_payment/`** (`escrow/views.py`) : lecture seule de la
      collecte `pending` en cours pour une commande, sans déclencher d'appel fournisseur —
      permet au frontend de retrouver une session déjà commencée. Permission objet identique à
      `initiate_payment` (buyer uniquement). 404 si rien en cours.
- [x] **`reconcile_pending_collects`** (`escrow/tasks.py`, beat `*/10`) : symétrique de
      `reconcile_pending_payouts` côté collecte — fait converger les `pending` bloqués (webhook
      jamais arrivé) via `verify_payment`, même bornage anti-retry-infini
      (`COLLECT_RECONCILIATION_MAX_ATTEMPTS`). Sans cette tâche, la contrainte unique
      bloquerait indéfiniment toute nouvelle tentative de paiement si personne ne revient
      relancer `initiate_payment`.
- [x] Settings `COLLECT_RECONCILIATION_MINUTES`/`_MAX_ATTEMPTS` (`back_sentaa/settings.py`,
      `.env.example`), mêmes valeurs par défaut que les payouts (30 min / 5 tentatives).

Point mineur résiduel, non bloquant (relevé par `escrow-reviewer`) : entre la réservation du
slot et sa mise à jour post-appel fournisseur, un lecteur concurrent (`pending_payment` ou une
2e requête `initiate_payment`) peut lire un payload transitoire avec `payment_flow`/
`checkout_url` encore vides — fenêtre de l'ordre de la latence réseau vers le fournisseur,
aucun impact financier (pas de second appel fournisseur déclenché). À surveiller si le
frontend doit un jour gérer ce cas ; ne justifiait pas de bloquer cette PR.

Fichiers touchés : `escrow/models.py`, `escrow/migrations/0012_paymenttransaction_checkout_url_
and_more.py`, `escrow/services/collect.py` (nouveau), `escrow/views.py`, `escrow/tasks.py`,
`escrow/tests.py`, `back_sentaa/settings.py`, `.env.example`.

## Questions ouvertes restantes
Voir `docs/AUDIT_BACKEND.md` §9. Un agent ne doit jamais trancher ces
questions seul — elles doivent être posées explicitement au développeur.

1. ~~Paiement multi-fournisseurs~~ — tranché en PR 4 (code mort supprimé), **rouvert et
   implémenté en PR 7** (KPay intégrateur principal, NotchPay secondaire, sélection via
   `PAYMENT_PROVIDER`) suite à un problème de fiabilité des webhooks NotchPay en prod.
   **2026-12-04 : KPay désactivé** (tarifs trop élevés), code conservé, NotchPay redevient
   le fournisseur actif par défaut — voir SPEC-03 ci-dessous.
2. ~~Clôture de commande~~ — **tranché en PR 3** (deux endpoints, un seul
   chemin de libération des fonds).
3. ~~`shipping_fee`~~ — **tranché en PR 1** (calcul serveur).
4. **Litiges/remboursements** (`disputed`/`refunded`) : besoin réel à
   implémenter, ou statuts à retirer du modèle ? — reste ouvert, bloque toute
   PR future sur ce sujet tant que non tranché.
5. ~~**Stockage des CV en production**~~ — **tranché (SPEC-06 lot 1, 2026-12-08)** :
   aucun S3 n'était configuré ; les CV passent sur un bucket privé Cloudflare R2 avec URL
   signée de 5 min.

## Dette mineure non planifiée (audit MINEUR restants)
À rescoper en PR7 "fiabilité" si jugé utile, ou traiter au fil de l'eau :
- Incohérence de visibilité publique (catégories/job-offers `AllowAny` vs
  listings `Auth`) — décision produit, pas juste technique.
- Pas de health check applicatif ni d'APM/Sentry.
- I/O tierce synchrone dans les vues (OTP, paiement, upload) — à déporter
  vers Celery pour la robustesse sous latence tierce.

## Hors plan — Refonte UI de l'admin (branche `feat/admin-ui`)
Jazzmin remplacé par `django-unfold` 0.90.0, tableau de bord sur mesure
(`back_sentaa/dashboard.py`, `templates/`, `static/css/sentaa_admin.css`). Aucune
permission ni logique métier modifiée. Tests : `back_sentaa/tests.py`.
Ajouté ensuite : mode sombre (Clair / Sombre / Système), listes en Tableau, Compact,
Cartes ou Grille (`static/js/sentaa_views.js`). Les surcharges de `templates/unfold/` et les
accroches du script sont à revérifier à chaque montée de version d'Unfold.

Constats faits pendant la refonte (antérieurs à celle-ci) :
- [x] **Règle #5** : plus de suppression ni de création de commandes, transactions et
      livraisons depuis l'admin.
- [x] **Règle #3** : commandes en consultation seule ; statut, coursier et code de livraison
      en lecture seule ; un enregistrement n'écrit que les champs modifiés.
- [x] **Élévation de privilèges** : droits d'accès et comptes staff réservés au
      superutilisateur ; actions coursier soumises à `change_user`.
- Revue `escrow-reviewer` de ces correctifs : les constats ci-dessous restent ouverts.

### Ouvert — CRITIQUE, à traiter avant la production
- [ ] **Détournement du reversement par l'API** : `listing` n'est pas en lecture seule dans
      `OrderSerializer` et `OrderViewSet` accepte l'update (sans permission objet : acheteur
      et vendeur). Un `PATCH {"listing": ...}` change le bénéficiaire du reversement.

### Ouvert — décision à prendre
- [ ] Plus aucun moyen applicatif de passer une commande en `disputed` / `refunded` (seul
      l'admin le permettait) : voir « Questions ouvertes » #4.
- [ ] Reversements `failed` ayant atteint la borne : aucune action « relancer » (seul le
      shell). Un transfert marqué `failed` par le fournisseur n'est jamais relancé.

### Ouvert — durcissement
- [x] `Listing.seller` modifiable dans l'admin (SPEC-04 lot 2).
- [x] Téléphone / mot de passe d'un membre modifiables avec `change_user` : permet de se
      connecter à sa place, puis d'ajouter un compte de paiement. Email (qui ouvre désormais
      le compte) et téléphone demandent `change_identity` (SPEC-05 lot 1) ; le mot de passe ne
      sert qu'à l'admin, dont les comptes sont réservés au superutilisateur.
- [x] `auth.change_group` permet de s'accorder des permissions ; la fiche d'un jeton affiche
      le refresh token en clair. Réserver Groupes et Jetons au superutilisateur.
- [x] Un staff avec `change_user` peut encore cocher `is_courier` sur sa propre fiche
      (faible : ce droit permet déjà d'approuver des coursiers).
- [x] Supprimer un compte coursier met `Delivery.courier` à NULL, même en cours de livraison.
- [ ] API `assign` sans garde de statut et `update-status` écrivant `Order.status` sans
      verrou : une commande terminée peut revenir en arrière.
- [ ] `release_escrow_funds` vérifie puis appelle le fournisseur : deux relances
      concurrentes peuvent déclencher deux appels (une seule ligne enregistrée).

### Ouvert — technique
- [ ] Django 5.0 n'est plus maintenu. Passer à 5.2 LTS permettrait de supprimer le correctif
      `_flatten_context` (`common/admin.py`) et de suivre les versions récentes d'Unfold.
- [ ] Libellés en anglais dans l'admin : champs de modèles sans `verbose_name` (migrations
      nécessaires) et quelques textes d'Unfold, livré sans traduction.

## Hors plan — NotchPay en mode push (branche `feat/notchpay-push-mode`)
Décision du développeur (2026-12-10) : NotchPay remplace KPay et fonctionne **uniquement en mode
push** (invite sur le téléphone), jamais en page hébergée. Référence : le skill
`.claude/skills/notchpay-integration` (constats vérifiés en sandbox le 10 décembre 2026).

- [x] Code (2026-12-10). `DEBUG=False pytest` : 386 passed (30 nouveaux dans
  `escrow/test_notchpay_push.py`) ; `ruff` propre.
  - Encaissement en deux appels (`POST /payments`, puis `POST /payments/{trx}` avec le canal
    `cm.mtn`/`cm.orange`) ; `phone_number` et `channel` deviennent obligatoires tant que le
    fournisseur actif n'a pas de page hébergée (KPay, éteint, la garde).
  - Authentification alignée sur le skill : clé publique dans `Authorization` sur tout appel,
    clé privée dans `X-Grant` pour `/transfers`. Avant, la clé privée partait dans
    `Authorization` et le bénéficiaire au format `recipient` : **confirmé en sandbox** :
    ces reversements ne pouvaient pas aboutir.
  - Transfert au format du skill (`channel`, `beneficiary{phone,name}`, `description`
    obligatoire) et envoi de notre clé d'idempotence comme `reference` : NotchPay refuse une
    référence déjà utilisée, ce qui règle côté fournisseur le point « à vérifier » de SPEC-02.
  - 422 du fournisseur (numéro invalide, ou d'un autre opérateur) ⇒ `400` côté API avec slot
    libéré, au lieu d'un `502` ; statut `expired` traité comme un échec.
- Revue `escrow-reviewer`, 1re passe : **changements demandés**, corrigés :
  - **B1 — paiement encaissé mais jamais crédité.** Si le 2e appel (qui déclenche l'invite)
    expire ou renvoie un 5xx, l'invite a pu partir. Le créneau était libéré sans garder le
    `trx` : l'acheteur validait, NotchPay encaissait, et ni le webhook ni la réconciliation ne
    retrouvaient le paiement. Désormais la ligne reste `pending` avec son `trx`
    (`charge_call_ambiguous`), l'appel répond 409, la réconciliation tranche ; une invite
    jamais partie expire chez NotchPay (`expired`, échec). Un 422 libère toujours le créneau.
  - **B2 — reversement rejeté (422).** Aucun double paiement possible (la référence envoyée
    ne sert qu'une fois). La ligne `failed` garde le détail du refus
    (`raw_response.error = payout_rejected`), clé non consommée, relances bornées à 5.
- Revue `escrow-reviewer`, 2e passe : **APPROUVÉ** (2026-12-10). Trois réserves non bloquantes :
  - **R1 — session « fantôme ».** Si le 5xx du 2e appel survient alors que l'invite n'est jamais
    partie, la commande reste bloquée sur cette session tant que NotchPay ne la passe pas en
    `expired`. Le délai d'expiration n'est pas documenté : **à confirmer en sandbox**.
  - **R2** : levée, voir « Vérifié en sandbox » plus bas (restent R1 et les webhooks réels).
  - **R3** : pas de test concurrent sur le push (dette mineure), voir plus bas.
- À traiter dans **SPEC-02**, relevé par la revue :
  - [ ] **B2, reste** : si l'appel d'un transfert a abouti chez NotchPay mais que la réponse
    est perdue, la relance reçoit un 422 « référence déjà utilisée » : le transfert existe
    mais reste `failed` localement, sans `trf.…`, jamais rattaché. Il faut l'état `submitted`
    de la spec et un moyen de retrouver le transfert (le skill ne documente pas de recherche
    par `merchant_reference`). Vérifié en sandbox : un 422 de validation ne consomme pas la
    référence.
  - [ ] **B3 — canal de reversement.** Le reversement part sur le canal de la collecte de
    l'acheteur avec le numéro du vendeur ou du coursier : acheteur MTN et vendeur Orange ⇒
    `cm.mtn` avec un numéro Orange ⇒ 422 « Invalid CM Mobile Money », rejoué à l'identique
    jusqu'à la borne. Les paiements entre opérateurs différents sont courants : c'est
    bloquant avant la production. Corrigé par le compte de paiement du bénéficiaire
    (décisions 1 et 2 de SPEC-02), ou à défaut par l'essai du canal suivant où `payout = 1` (sûr : un 422 de validation ne
    consomme pas la référence, vérifié en sandbox).
  - Aucun test concurrent ajouté sur le push : la contrainte unique « une collecte `pending`
    par commande » et la reprise de session (testée) l'assurent.
- **Vérifié en sandbox** (2026-12-10, clés de test valides ; scripts jetables hors dépôt, clés
  lues dans l'environnement) :
  - Le vrai `NotchPayClient` de bout en bout : push MTN et Orange (`complete` ⇒ `successful`),
    numéros d'échec `…002` et `…004` ⇒ `failed`, montant et devise relus identiques à ceux
    envoyés (`transaction.amount`, `transaction.currency` : le contrôle R-27 lit les bons
    champs), numéro Orange sur le canal MTN ⇒ `PaymentRejectedError`, transfert MTN ⇒
    `successful`, même référence rejouée ⇒ refusée, transfert Orange ⇒ refusé.
  - **Ancien code, ne pouvait pas aboutir contre le sandbox** : `GET /payments/{trx}` et
    `GET /transfers/{trf}` avec la clé privée dans `Authorization` renvoient `401` ; l'ancien
    format de transfert (`recipient`) donnait `401`, puis `422 « channel required »` même avec
    `X-Grant`. Donc, avant ce lot, ni la réconciliation des collectes et des reversements ni
    les reversements eux-mêmes ne fonctionnaient : le webhook était le seul chemin de crédit.
    Si staging contient des lignes `pending` ou `failed` de cette période, les revoir.
  - `GET /channels` : MTN `payout = 1`, Orange `payout = 0` (retraits Orange refusés par
    NotchPay : « The selected channel is invalid »).
  - Un `422` de validation sur un transfert (numéro d'un autre opérateur) **ne consomme pas la
    référence** : réessayer sur l'autre canal avec la même clé d'idempotence est sûr.
  - Sandbox : `fees = []`, `charge = customer`, `amount == amounts.total`.
- Reste **non vérifié** : le délai d'expiration d'une invite jamais partie (R1), les webhooks
  réels (signature `hsk_…`, format, événements `transfer.*`), les frais et `charge` en
  production, `/channels` en live.
- Écarts du skill **non traités dans ce lot** :
  - [ ] **Orange en maintenance pour les retraits** (`payout=0` dans `/channels`, décembre
    2026) : un vendeur ou un coursier Orange ne peut pas être payé aujourd'hui. Lire
    `GET /channels?country=CM` avant chaque encaissement et retrait (cache de quelques
    minutes), et renvoyer une erreur listant les opérateurs disponibles. Pèse sur les
    décisions 2 et 3 de SPEC-02.
  - [ ] **Vérification active** : le webhook NotchPay n'arrive qu'une fois sur cinq. Il faut une
    consultation programmée après chaque invite (15 s, 30 s, 1, 2, 3, 5, 10, 20, 30 min), un
    balayage toutes les 10 min, et un endpoint « J'ai payé » limité en débit. Aujourd'hui, la
    réconciliation ne reprend une collecte qu'après 30 minutes.
  - [ ] Webhook : alerte critique sur `transfer.reversed` (aucune écriture automatique),
    montant à lire dans `data.amount` et non `data.amounts.total`.
  - [ ] Frais de retrait à la charge du marchand, en plus du montant (le solde NotchPay est
    débité de `amount + fee`) : à intégrer au calcul de marge de SPEC-07, et solde à
    surveiller (`GET /balance`).
  - Le secret de signature du webhook s'appelle `NOTCHPAY_WEBHOOK_HASH` ici et
    `NOTCHPAY_HASH_KEY` dans le skill : c'est la même clé `hsk_…`, nom conservé.
- ⚠️ `.env` local du développeur : `PAYMENT_PROVIDER=kpay` y est encore, ce qui fait échouer
  `manage.py` (`escrow.E001`). Mettre `notchpay` ou supprimer la ligne.

## Revue backend de décembre 2026 — specs à planifier
Revue complète en lecture seule de `dev` (`6006eee`) : 85 remarques (`R-01` à `R-85`), dont
15 P0, consignées dans `docs/REVUE_BACKEND_2026-12.md` et traitées par 9 specs dans
`docs/specs/` (index et ordre d'exécution : `docs/specs/README.md`). Les points ouverts
ci-dessus y sont tous repris (statut « suivi »). Chaque spec liste ses décisions à trancher :
un agent ne doit pas commencer une spec dont les décisions bloquantes ne sont pas consignées
ici.

- [ ] SPEC-01 — Cycle de vie de la commande et sorties d'escrow (P0, décisions produit requises)
  - Décisions tranchées par le développeur (2026-12-23) :
    - Décisions 1 et 2 (unicité, réservation) : **stock** (`Listing.quantity`), et
      **plusieurs unités par commande**. Les unités sont retirées du stock dès la création de
      la commande et remises si elle expire, est annulée, ou est remboursée avant expédition.
    - Décision 3 (délais) : **30 min** pour payer, **72 h** pour expédier, **72 h** pour
      confirmer la réception, avec un rappel à mi-délai. Réglables par variables
      d'environnement.
    - Décision 4 (litige) : ouvert par l'**acheteur seul**, entre la livraison et la
      libération automatique, avec motif, message et photos ; tranché par le staff dans
      l'admin, **tout ou rien** (vendeur payé, ou acheteur remboursé).
    - Décision 5 (remboursement) : **tout, sauf la livraison effectuée**. Frais de service
      toujours remboursés ; frais de livraison gardés seulement si le coursier a livré.
    - Décision 6 (coursier) : payé **à la livraison** (inchangé).
    - Décision 7 (livraison échouée) : course **reproposée une fois** à d'autres coursiers ;
      au second échec, acheteur remboursé, retour de l'article géré par le staff.
    - Décision 8 (offres) : une offre acceptée est valable **24 h** et ne sert qu'à **une
      seule commande**.
  - [ ] Implémentation (branche `feat/spec-01-order-lifecycle`, 2026-12-23).
    - `OrderLifecycleService` : seul endroit qui écrit `Order.status` (vérifié par un test),
      table `ALLOWED_TRANSITIONS`, une méthode par transition. Statuts ajoutés : `cancelled`,
      `refund_pending` ; `received` supprimé. Verrous toujours dans le même ordre : commande,
      livraison, annonce.
    - `Order.deadline_at` : échéance de la prochaine action automatique, fixée à chaque
      transition. Tâches `expire_unpaid_orders`, `refund_unshipped_orders`,
      `check_overdue_deliveries`, `auto_release_delivered_orders` (`escrow/tasks.py`).
    - Stock : `marketplace/stock.py`, seul endroit qui modifie `Listing.quantity`. Contrainte
      `quantity >= 0` en base. Elle remplace la contrainte « une commande vivante par
      annonce » de la spec, incompatible avec un stock. `Order.holds_stock` empêche de rendre
      deux fois les mêmes unités.
    - Remboursement : `Payout(kind="refund")`, vers le numéro qui a payé. Contrainte
      `unique_settlement_per_order` : vendeur payé **ou** acheteur remboursé, jamais les deux.
      Un paiement tardif sur une commande annulée est rendu en entier (clé
      `refund_late:{collecte}`), la commande reste `cancelled`.
    - Litige : `POST /api/orders/{id}/dispute/`, modèles `Dispute` et `DisputeImage` ; écran
      admin « Litiges », permission dédiée `escrow.arbitrate_order`.
    - Livraison échouée : `fail_delivery`. Le coursier qui a échoué ne peut pas reprendre la
      course, le code de confirmation change. Action admin « Déclarer échouée » pour un
      coursier injoignable.
    - Choix faits pendant l'implémentation, **à confirmer** :
      - L'expiration attend l'issue d'un paiement déjà lancé, jusqu'à ce que la
        réconciliation ait interrogé le fournisseur (webhook perdu), plutôt que d'annuler puis
        rembourser. Au pire (fournisseur muet), environ 2 h au lieu de 30 min.
      - Une offre porte sur une quantité (`Offer.quantity`, 1 par défaut), à un prix par
        unité ; elle ne s'applique qu'à une commande de cette quantité exacte. Sinon un prix
        négocié pour 1 unité vaudrait pour 100.
      - Frais de livraison inchangés quelle que soit la quantité (un trajet).
      - L'offre est consommée même si la commande est annulée (lecture stricte de la
        décision 8). Comme une 2e offre sur la même annonce est refusée (`unique_together`,
        R-41, SPEC-04 lot 2), l'acheteur ne peut alors plus négocier.
      - Commande expédiée puis silence du coursier : alerte au staff après 72 h (délai non
        prévu par la spec), aucun mouvement d'argent. Course reproposée que personne ne
        prend sous 72 h : remboursement.
      - Rappel à mi-délai aussi pour le vendeur (push), avant le remboursement.
      - Photos de litige sur le stockage privé des CV (bucket R2, dossier `disputes/`), et
        non sur Cloudinary : elles peuvent montrer une adresse ou un visage.
    - Fichiers hors de la liste de la spec, nécessaires : `marketplace/stock.py`,
      `marketplace/serializers.py`, `views.py`, `admin.py` (stock, offres),
      `escrow/services/payouts.py` (remboursement), `escrow/services/delivery_hooks.py`,
      `logistics/models.py`, `services.py`, `serializers.py`, `admin.py` (réassignation),
      `notifications/tasks.py` et ses modèles d'email (rappels),
      `back_sentaa/dashboard.py`, `admin_ui.py`, `.env.example`.
    - **Changements de contrat pour l'app Flutter** :
      - Statuts de commande `cancelled` et `refund_pending` ; `received` n'existe plus.
        Statut d'annonce `reserved`, statut de livraison `cancelled`.
      - Commande : `quantity` à la création (1 par défaut) ; `unit_price`, `deadline_at`,
        `dispute` en lecture. `item_price` est le total des unités.
      - `POST /api/orders/{id}/cancel/` (acheteur, avant paiement) et
        `POST /api/orders/{id}/dispute/` (multipart : `reason`, `description`, `images`).
      - Annonce : `quantity`, fixée à la création puis **ignorée** par `PATCH`/`PUT` ;
        `POST /api/listings/{id}/stock/` avec `{"change": n}` ajoute ou retire des unités.
        `GET /api/listings/?seller=<son id>` montre aussi au vendeur ses annonces épuisées.
        Offre : `quantity`, `expires_at`.
      - `update-status`, `assign` et `confirm-delivery` peuvent répondre 409.
    - Remboursement refusé (numéro fermé, ou inconnu) : le staff rembourse autrement puis le
      déclare dans l'admin (« Remboursement fait à la main », permission `relaunch_payout`).
    - Migrations `0015` à `0017` (escrow), `0005` (marketplace, logistics), répétées en aller
      et retour sur une base d'essai avec un historique litigieux. Échéances comptées depuis
      la migration. Une annonce déjà commandée passe à 0 exemplaire ; ses commandes non
      payées en trop sont annulées.
    - Revue `escrow-reviewer`, 1re passe (2026-12-23) : **changements demandés**, aucun point
      bloquant. Corrigés : M1 (paiement à temps annulé si le webhook est perdu), M2
      (remboursement refusé sans issue), M3 (stock écrasé en modifiant l'annonce), mineurs
      1 à 8 (le 6 par une alerte seulement).
    - 2e passe : **changements demandés**, corrigés : N1 (remboursement manuel ou relance
      malgré un virement connu d'une seule tentative ; la relance de SPEC-02 avait la même
      faille), N2 (une collecte en erreur bloquait la réconciliation et l'expiration).
    - [x] 3e passe : **APPROUVÉ** (2026-12-23), ni bloquant ni majeur. `DEBUG=False pytest` :
      506 passed, dont 69 dans `escrow/test_spec01_lifecycle.py` ; `ruff` et `black` propres.
    - Exploitation : après 5 erreurs inattendues sur une collecte réellement payée, la commande
      est annulée sans remboursement automatique (une ERROR Sentry à chaque essai). Remettre
      `reconciliation_attempts` à 0 dans l'admin « Transactions » déclenche le remboursement.
    - [ ] Pendant le déploiement : donner `view_dispute` et `arbitrate_order` aux groupes
      staff habilités ; arrêter `celery_worker` et `celery_beat` avant la migration.
      `ESCROW_PENDING_REMINDER_HOURS` et `RECEPTION_REMINDER_DAYS` disparaissent.
    - [ ] À vérifier en sandbox : un remboursement réel vers le numéro de l'acheteur.
  - Hors scope, relevé pendant l'implémentation :
    - Reversements (SPEC-02), relevé par la 3e passe de revue :
      - Deux réponses perdues de suite puis la première qui arrive : rattacher ce transfert
        échoue en 500 (`unique_live_transaction_per_payout`). Clore d'abord l'autre tentative.
      - La relance simple d'un échec certain n'interroge pas le fournisseur : si celui-ci
        change d'avis, l'argent repart. Appeler `_refuse_if_alive` dans tous les cas.
      - `_known_references` ignore `external_ref`, où l'ancien système rangeait la référence
        (ces reversements restent protégés par `uncertain`).
    - Un vendeur ne peut pas refuser une commande payée (il attend l'échéance), et un
      acheteur ne peut pas annuler après paiement : non tranché par la spec.
    - Rien ne limite le nombre de commandes non payées par acheteur : il peut bloquer le
      stock d'une annonce par tranches de 30 min (SPEC-09).
    - Le retour de l'article au vendeur (litige, échec) n'est pas suivi dans l'application :
      seulement une alerte Sentry et `Delivery.previous_courier`.
    - Course réassignée après récupération du colis : il est encore chez le premier coursier,
      alors que le second est envoyé chez le vendeur. Le staff reçoit une alerte Sentry et
      organise la remise ; aucun parcours dans l'application (décision produit).
- [ ] SPEC-02 — Reversements fiables (P0)
  - Décisions tranchées par le développeur (2026-12-22) :
    - Décision 1 (compte de paiement) : numéro **distinct** du numéro de connexion, vérifié
      par un code SMS envoyé dessus. **Remplacée le 2026-12-24**, faute de budget SMS : code
      envoyé à l'**email** du titulaire et numéro **saisi deux fois**. Risque accepté : rien ne
      prouve que le numéro est le bon, une erreur répétée deux fois paie quelqu'un d'autre.
    - Décision 2 (opérateur) : **déclaré** par l'utilisateur, pas déduit du préfixe.
    - Décision 3 (sans compte) : **seul le reversement est bloqué**, fonds conservés, reprise
      dès la vérification d'un compte.
    - Décision 4 (relance) : **automatique et bornée**, seulement après un échec confirmé, avec
      une nouvelle référence par essai (`release:{order}:attempt:{n}`) ; ensuite, manuelle.
    - Décision 5 (alertes) : **Sentry** (logs `ERROR`).
    - Opérateur fermé aux retraits (Orange en décembre 2026) : reversement **mis en attente**
      et envoyé à la réouverture, pas `failed`.
  - [ ] Implémentation (branche `feat/spec-02-payouts`, 2026-12-22).
    - Modèle `Payout` créé dans la transaction de clôture ou de livraison ; exécution par
      `escrow.tasks.execute_payout`, seul chemin vers `initialize_transfer` ; filet
      `reconcile_pending_payouts` toutes les 5 min. Une `PaymentTransaction` par tentative,
      une seule vivante par reversement (`unique_live_transaction_per_payout`).
    - Issue inconnue (timeout, 5xx, 409, « reference already taken », crash) : reste
      `submitted`, alerte, jamais renvoyée automatiquement. Un 422 sur les données (numéro
      refusé) passe directement `failed` : renvoyer la même demande ne servirait à rien.
    - Admin « Reversements » : relancer, déclarer « jamais envoyé » ou rattacher un transfert
      (`trf.…`, contrôlé chez NotchPay). Permission dédiée `escrow.relaunch_payout`.
    - API : `/api/me/payout-accounts/` (GET, POST), `{id}/verify/`, `{id}/request-otp/`,
      `{id}/set-default/`. Codes isolés de ceux de la connexion.
    - Migration `0014` : reprend l'historique sans rien rejouer. Les reversements échoués ou
      sans trace arrivent en `failed` et `uncertain` : relance impossible sans attester un
      contrôle chez NotchPay.
    - Revue `escrow-reviewer`, 1re passe : **changements demandés**, corrigés : B1 et B2
      (reversement historique renvoyé seul, ou relancé sans contrôle), B3 (`submitted` avec
      référence sans issue, `reversed` ignoré), M1 à M3, m1, m3, m5.
    - Revue `escrow-reviewer`, 2e passe : **APPROUVÉ** (2026-12-22), aucun point bloquant.
      Réserves corrigées ensuite : N1 (clore un échec incertain qui a en fait été payé), N2
      (NotchPay réinterrogé avant une relance attestée), N3 à N5, N7, N8. N6 : les lignes
      `pending` d'un double reversement historique ne sont plus vérifiées, relever les
      `WARNING` « Reprise : … » de la migration.
    - Non traité : m2 (contrôle NotchPay fait dans la transaction de la page admin, sans
      verrou de ligne) ; m4 (après un numéro refusé, le bénéficiaire est prévenu mais c'est le
      staff qui relance).
    - Push : « Paiement reçu » n'est envoyé qu'une fois le virement confirmé (avant : dès la
      clôture) ; à la clôture, le vendeur reçoit « Vente confirmée ».
    - Fichiers hors de la liste de la spec, nécessaires : `back_sentaa/dashboard.py` et
      `admin_ui.py` (écran et compteur des reversements), `users/services/otpservice.py`,
      `users/permissions.py`, `users/admin.py`, `.env.example`.
    - `PAYOUT_RECONCILIATION_MINUTES` disparaît, remplacé par `PAYOUT_STUCK_ALERT_MINUTES`
      (120).
    - [ ] Avant le déploiement : `EMAIL_HOST` renseigné (sinon aucun code n'est reçu et aucun
      compte ne peut être vérifié) ; écran « compte de paiement » dans l'app.
    - [ ] Pendant le déploiement : arrêter `celery_worker` et `celery_beat` avant la
      migration (l'ancien code pourrait relancer un virement pendant la reprise), puis donner
      `view_payout` (et `relaunch_payout` aux personnes habilitées) aux groupes staff.
    - [ ] À vérifier en sandbox : format réel de `GET /channels` (la doc publique et le skill
      divergent ; lecture tolérante) et présence de `merchant_reference` et `amount` dans
      `GET /transfers/{trf}` (sans `amount`, aucun rattachement manuel n'est possible).
  - [ ] Vérification des comptes de paiement par email (branche
    `feat/spec-02-payout-email-code`, à merger après SPEC-05 lot 1).
    - [x] Code (2026-12-24). `DEBUG=False pytest` : 598 passed (6 tests échouaient avant
      correctif) ; `ruff` et `black` propres. Mêmes réserves que SPEC-05 lot 1 (faux Redis).
      Migration jouée sur des comptes existants, puis en retour arrière.
      - `PAYOUT_ACCOUNT_CODE_CHANNEL` : `email` (défaut) ou `sms`. L'email rappelle
        l'opérateur et le numéro, pour repérer une erreur avant de confirmer.
      - `PayoutAccount.verified_by` (migration `users/0010`) garde le canal utilisé, visible et
        filtrable dans l'admin.
    - **Changement de contrat pour l'app Flutter** : `POST /api/me/payout-accounts/` exige
      `msisdn_confirm` ; le code arrive par email. 400 si le membre n'a pas d'email.
    - [ ] Quand le budget SMS sera décidé : enregistrer l'expéditeur chez MTN (environ 3
      semaines), passer `PAYOUT_ACCOUNT_CODE_CHANNEL=sms` et `SMS_BACKEND=twilio`, puis faire
      revérifier les comptes `verified_by="email"` (parcours à coder).
  - Hors scope, relevé pendant l'implémentation :
    - Webhooks `transfer.*` toujours ignorés (`escrow/views.py`) : ils permettraient de
      rattacher seuls un transfert dont la réponse est perdue, et d'alerter sur
      `transfer.reversed`.
    - Le remboursement (`kind = refund`) : ajouté par SPEC-01.
- [ ] SPEC-03 — Encaissement et webhooks (P0)
  - Décisions tranchées par le développeur (2026-12-04) :
    - Décision 1 (écart de montant, R-27) : montant **supérieur** ⇒ commande créditée,
      erreur loggée (Sentry) pour rembourser l'excédent à la main ; montant **inférieur**,
      autre devise ou montant absent de la réponse fournisseur ⇒ collecte `failed`, pas de
      crédit, erreur loggée pour remboursement manuel. Contrôle actif par défaut
      (`COLLECT_AMOUNT_CHECK=enforce`), `log` disponible sans redéploiement.
    - Décision 2 (arrondi XAF, R-28) : `service_fee` et `shipping_fee` arrondis à l'**entier
      supérieur**.
    - Décision 3 (rodage du contrôle de montant) : la spec recommandait une semaine en mode
      « log seulement ». Le développeur a choisi le **blocage dès le départ**
      (`COLLECT_AMOUNT_CHECK=enforce`), la prod n'étant pas lancée. Contrepartie : un mauvais
      nom de champ refuserait tous les paiements, et l'acheteur pourrait repayer. À
      vérifier sur staging par un vrai paiement sandbox NotchPay **avant l'ouverture**
      (commande `paid_escrow`, aucune ligne `raw_response__has_key="amount_mismatch"`).
  - [ ] Lot 1 — R-23 à R-28 (branche `feat/spec-03-lot1-collect`).
    - [x] Code (2026-12-04). `pytest` en `DEBUG=False` (comme la CI) : 316 passed, dont 36
      nouveaux dans `escrow/test_spec03_collect.py` (34 échouent sans le correctif, les 2
      autres sont des non-régressions) ; `ruff` et `black` propres ; aucune migration.
      - R-23 : fournisseur injoignable pendant la revérification d'une collecte périmée ⇒
        ligne laissée `pending`, `initiate_payment` répond 409 sans ouvrir de 2e session ; la
        réconciliation tranche.
      - R-24 : webhook refusé (401) si son secret est vide hors DEBUG ; checks Django
        `escrow.E001` (fournisseur actif inconnu ou désactivé) et `escrow.E002` (secret
        webhook du fournisseur actif vide hors DEBUG), joués par `migrate` au démarrage.
      - R-26 : la `Delivery` est créée dans la transaction du crédit, le dispatch passe
        après commit par la tâche `logistics.tasks.notify_nearby_couriers_task` (5
        relances). Push et dispatch en `on_commit(robust=True)` : un broker en panne ne fait
        plus échouer le webhook.
      - R-27 : `ProviderResult.amount`/`currency` ; contrôle dans
        `apply_verified_collect_result` (webhook et réconciliation). Champs NotchPay
        vérifiés dans sa doc (`transaction.amount`, `transaction.currency`).
      - R-28 : `to_xaf_units` refuse les centimes au lieu de tronquer ; frais arrondis ;
        commande refusée (400) si le prix ou l'offre acceptée a des centimes.
      - R-25 : `location = /api/kpay-webhook/` dans `nginx/nginx.conf`. Filtrage par IP non
        fait : KPay ne publie pas ses adresses (doc en maintenance).
      - R-29 non traité (suivi, hors lot 1).
    - **KPay désactivé** (demande directe du développeur, hors spec) : `KPAY_ENABLED`
      (défaut `false`), `PAYMENT_PROVIDER` par défaut `notchpay`. Désactivé, KPay n'ouvre
      plus aucune collecte ni reversement et son webhook répond 404 ; les transactions déjà
      ouvertes chez lui convergent toujours par la réconciliation. Pour le rallumer :
      `KPAY_ENABLED=true`, puis `PAYMENT_PROVIDER=kpay`. ⚠️ Avant de le rallumer, vérifier
      les noms des champs montant/devise de `GET /api/v1/payments/{id}` (supposés
      `amount`/`currency`, non vérifiés) et passer `COLLECT_AMOUNT_CHECK=log` une semaine.
    - Fichiers hors de la liste de la spec (signalés) : `escrow/serializers.py` (arrondi à
      la création, exigé par R-28), `logistics/tasks.py` (nouvelle tâche de dispatch, R-26),
      `.env.example`, `escrow/tests.py` (tests existants alignés : webhooks signés, montants
      dans les mocks `verify_payment`, KPay activé explicitement, frais arrondis).
    - Revue `escrow-reviewer`, 1re passe : un point bloquant (B1, défaut `enforce`), tranché
      par la décision 3 ci-dessus. Corrigé à sa demande :
      - montants `NaN`/`Infinity` du fournisseur traités comme absents (sinon la
        réconciliation plantait en boucle) ;
      - écart consigné dans `raw_response["amount_mismatch"]` (`kind` = `short`, `excess`,
        `currency` ou `missing`), pour retrouver les paiements à rembourser par requête ;
      - log de réconciliation non trompeur sur un refus de montant ;
      - reversement vendeur/coursier sans fournisseur actif disponible : ligne `failed`
        reprise par la réconciliation, au lieu d'une exception après clôture de la commande.
      5 tests ajoutés (41 dans `escrow/test_spec03_collect.py`) ; `DEBUG=False pytest` :
      321 passed.
    - [x] Revue `escrow-reviewer`, 2e passe : **APPROUVÉ** (2026-12-04), aucun point
      bloquant ; ses deux remarques mineures sont appliquées (`kind` distinct pour devise et
      montant absent, assert `external_ref` sur le test coursier). `DEBUG=False pytest` :
      321 passed.
    - [ ] Avant le merge, dans le `.env` de **staging et prod** :
      - `PAYMENT_PROVIDER=notchpay` (ou supprimer la ligne) et `NOTCHPAY_WEBHOOK_HASH`
        renseigné. Sinon `migrate` échoue au démarrage (`escrow.E001`/`E002`) et le
        conteneur `web` ne démarre pas.
      - Garder `KPAY_API_KEY`/`KPAY_SECRET_KEY` tant que
        `PaymentTransaction.objects.filter(provider="kpay", status="pending")` n'est pas vide :
        le webhook KPay répond 404, la réconciliation est leur seule voie de sortie.
      - Chercher les commandes ou collectes ouvertes avec des centimes (`total_amount`,
        `item_price - service_fee`, `shipping_fee`) : une collecte tronquée sera refusée
        (montant inférieur), un reversement avec centimes échouera jusqu'à intervention.
  - Relevé pendant le lot 1, hors scope :
    - `back_sentaa/test_operations.py::test_probes_are_not_redirected_to_https` échoue avec
      un `.env` local en `DEBUG=True` (`SECURE_REDIRECT_EXEMPT` n'est défini que si
      `DEBUG=False` au chargement des settings) ; vert en CI. **Corrigé (2026-12-08)** :
      `SECURE_REDIRECT_EXEMPT` sorti du bloc `if not DEBUG` (sans effet tant que
      `SECURE_SSL_REDIRECT` est faux). `pytest` en `DEBUG=True` : 322 passed.
    - `marketplace` accepte des prix avec centimes (`Listing.price`,
      `Offer.proposed_price`) : la commande les refuse désormais, mais la saisie devrait
      être bloquée dès l'annonce (SPEC-04 lot 2 ou SPEC-09).
    - Une collecte dont le fournisseur reste durablement injoignable (ex. clés KPay
      révoquées) bloque l'acheteur en 409 sur cette commande, sans outil d'exploitation pour
      la débloquer (seul le shell) — à prévoir avec l'action « relancer » de l'admin.
    - Un paiement refusé pour montant insuffisant libère le slot : l'acheteur peut repayer,
      le premier encaissement est à rembourser à la main (mécanisme : SPEC-02).
    - `apply_verified_collect_result` écrit `paid_escrow` sans vérifier
      `order.status == "pending"` ; non exploitable aujourd'hui grâce à la contrainte d'une
      seule collecte `pending` par commande (SPEC-01).
    - Une commande encaissée via KPay sera reversée via NotchPay (fournisseur actif) :
      prévoir la trésorerie NotchPay en conséquence.
    - La suite de tests semble envoyer des événements à un vrai DSN Sentry quand le `.env`
      local en définit un (« Sentry is attempting to send 1 pending events ») : neutraliser
      `SENTRY_DSN` dans `conftest.py` (SPEC-08).
  - [x] Lot 2 — R-65, extraction en service (branche `feat/spec-03-lot2-collect-service`).
    - [x] Code (2026-12-08). `_reserve_collect_slot`, `_resolve_stale_pending` et
      l'orchestration d'`initiate_payment` déplacés de `escrow/views.py` (496 → 309 lignes)
      vers `escrow/services/collect.py` : `CollectService.start(order, ...)` renvoie la
      collecte `pending` ou lève `OrderNotPayable`, `CollectVerificationPending`,
      `CollectAlreadyInProgress`, `CollectInitializationFailed`, que la vue traduit en
      400/409/409/502 (messages inchangés). `current_pending_collect(order)` est partagé
      avec `pending_payment`. Aucun changement de comportement.
      `DEBUG=False pytest` : 334 passed, dont 12 nouveaux dans
      `escrow/test_collect_service.py` (service appelé sans vue : course réelle sur la
      contrainte unique, commande non payable, fournisseur injoignable, désactivé ou en
      refus, sessions périmées) ; `ruff` et `black` propres ; aucune migration.
    - Écart au critère « le lot 2 ne modifie aucun test existant » : deux tests de
      `escrow/tests.py` visaient des chemins internes de la vue
      (`patch("escrow.views._reserve_collect_slot")`, `assertLogs("escrow.views")`). Seule
      leur cible passe à `escrow.services.collect` ; aucune assertion modifiée.
    - [x] Revue `escrow-reviewer` : **APPROUVÉ** (2026-12-08), aucun point bloquant.
      Remarques mineures appliquées : sous-classe de `CollectError` non mappée ⇒ 502
      générique au lieu d'un `KeyError` (500) ; 3 branches testées aussi au niveau service.
      Remarque à reporter dans la PR : 4 messages de log passent du logger `escrow.views` à
      `escrow.services.collect` (aucun filtre `LOGGING` ne dépend du nom ; vérifier
      qu'aucune alerte Sentry ne filtre sur `escrow.views`).
    - R-29 (`initializing: true` tant que `provider_reference` est vide) non traité : c'est
      un changement de la réponse API, hors d'un lot « sans changement de comportement ».
- [ ] SPEC-04 — Intégrité et autorisations (P0 lot 1 : retrait de l'update sur `Order`)
  - Décision 1 (destination de livraison, R-05) : **jamais modifiable après création** —
    annuler et recréer la commande (recommandation par défaut de la spec, retenue faute
    d'arbitrage contraire). Pas d'action `update_destination`.
  - Décisions tranchées par le développeur (2026-12-23), pour le lot 2 :
    - Décision 2 (négociation, R-41) : nouvelle offre **autorisée** après un refus, une seule
      négociation **ouverte** à la fois par acheteur et par annonce.
    - Décision 3 (offre d'emploi, R-33) : endpoints dédiés **`activate` / `deactivate`**.
    - Décision 4 (double rôle, R-34) : un recruteur **peut aussi postuler** ; filtre `?role=`
      pour séparer candidatures reçues et envoyées.
  - [x] Lot 1 — R-03, R-04, R-05 (branche `fix/spec-04-lot1-order-update`) :
    `UpdateModelMixin` retiré de `OrderViewSet` (`PATCH`/`PUT` ⇒ 405) ; `OrderSerializer`
    entièrement en lecture seule ; création via `OrderCreateSerializer` (entrée limitée à
    `listing` et `destination_*`, montants calculés côté serveur, `validate` sans
    `KeyError` ; ferme aussi l'écriture de `payment_reminder_sent_at` /
    `reception_reminder_sent_at` au POST). Réponse du POST et schéma OpenAPI inchangés
    (`extend_schema`, réponse 201 = `Order`). 9 tests dans `escrow/tests.py` (6 échouaient
    avant correctif). `pytest` : 248 passed. Revu par `escrow-reviewer` : approuvé.
    À vérifier avant le merge : aucun écran Flutter n'appelle `PATCH`/`PUT
    /api/orders/{id}/` (la copie locale de l'app n'en contient pas, mais elle ne
    référence pas du tout `/orders/`).
  - Hors scope, relevé pendant la revue du lot 1 (absent de la revue de décembre) :
    `destination_latitude`/`destination_longitude` ne sont pas bornées (-90/90,
    -180/180) à la création de commande (`escrow/serializers.py`). À rattacher à SPEC-01
    ou au lot 2.
  - [x] Lot 2 — jobs, chat, marketplace, admin, garde-fou transverse (branche
    `feat/spec-04-lot2-permissions`).
    - [x] Code (2026-12-23). `DEBUG=False pytest` : 562 passed, dont 56 nouveaux (40 des
      nouveaux tests échouaient avant correctif) ; `ruff` et `black` propres. Exécuté sous
      Windows avec un faux Redis et un canal WebSocket en mémoire : la CI reste la référence
      pour le vrai Redis. Migrations jouées depuis zéro, puis en retour arrière.
      - Candidatures (R-30, R-31) : plus de `PUT`/`PATCH` (405) ; `DELETE` réservé au candidat
        (`IsApplicant`, 403 pour le recruteur). Postuler deux fois, ou à sa propre offre : 400.
      - Offres d'emploi (R-32, R-33) : `company` et `company_name` imposés par le profil du
        recruteur à chaque écriture. `activate` exige une entreprise vérifiée, comme la
        création ; `deactivate` non. L'auteur garde l'accès à ses offres désactivées.
      - Chat (R-35, R-36) : `order` limité aux commandes de l'utilisateur ; `listing` aux
        annonces en vente, ou déjà liées à lui par une commande ou une conversation.
        Création sous verrou de l'annonce (pas de contrainte unique, donc pas de migration).
      - Annonces (R-39, R-40) : `DELETE` archive une annonce qui a des commandes (204, plus
        de 500) ; action `archive` ; le vendeur accède à toutes ses annonces.
      - Offres de prix (R-41, R-43) : contrainte partielle `unique_open_offer_per_buyer`
        (migration `marketplace/0006`), prix obligatoire et positif pour `counter`, réponses
        sous `select_for_update`.
      - Admin (R-44) : vendeur d'une annonce et statut d'une offre en lecture seule ; Groupes
        et Jetons réservés au superutilisateur ; refresh token jamais affiché ; un staff ne
        modifie plus `is_courier` sur sa fiche ; `Delivery.courier` et `previous_courier` en
        `PROTECT` (migration `logistics/0006`, sans effet en base).
      - Garde-fou : `back_sentaa/test_viewset_permissions.py` parcourt les routes. Un nouveau
        ViewSet exposant update ou destroy le fait échouer tant qu'il n'est pas couvert.
    - Ajouts au tableau de la spec, même objectif :
      - `Listing.company` avait la même faille que R-32 : n'importe qui pouvait afficher le
        badge vérifié d'une autre entreprise. Refusé (400) si ce n'est pas la sienne.
      - Prix d'annonce et d'offre entiers en FCFA, coordonnées de destination bornées : deux
        points relevés aux lots précédents et rattachés à ce lot.
    - **Changements de contrat pour l'app Flutter** :
      - `PUT`/`PATCH /api/job-applications/{id}/` n'existent plus : retirer puis repostuler.
        `GET /api/job-applications/?role=recruiter|applicant` ; sans `role`, inchangé.
      - `POST /api/job-offers/{id}/activate/` et `/deactivate/`. `company` et `company_name`
        envoyés sont ignorés.
      - `POST /api/listings/{id}/archive/`. `GET /api/listings/?seller=<son id>` n'affiche les
        annonces archivées qu'avec `&status=archived`.
      - Offre de prix : 400 si une négociation est déjà ouverte ; prix avec centimes refusé.
    - [ ] Avant le merge : vérifier qu'aucun écran Flutter ne modifie une candidature.
    - [ ] Après le déploiement sur staging : chercher les rattachements frauduleux antérieurs,
      `JobOffer.objects.filter(company__isnull=False).exclude(company__owner=F("recruiter"))`
      et `Listing.objects.filter(company__isnull=False).exclude(company__owner=F("seller"))`.
  - Relevé pendant le lot 2, hors scope :
    - Aucune action ne remet en vente une annonce archivée (seul l'admin le peut) : décision
      produit.
    - Une offre d'emploi désactivée par le staff peut être réactivée par son recruteur : il
      faudra un état de modération distinct (SPEC-09).
    - Supprimer une offre d'emploi supprime encore ses candidatures en cascade, et un candidat
      refusé peut retirer sa candidature puis repostuler.
- [ ] SPEC-05 — Authentification et compte (P1)
  - Décisions tranchées par le développeur (2026-12-24) :
    - Décision 1 (canal, R-55) et 2 (inscription, R-49) : **email uniquement**. Pas de budget
      SMS décidé par la direction : Twilio reste dans le code, non branché. Le numéro est
      **déclaré, non vérifié** ; il sera vérifié quand le budget existera. Prévoir la
      **connexion avec Google**.
    - Décision 3 (R-50) : email **obligatoire** et vérifié à l'inscription.
    - Décision 4 (R-47, R-48) : 3 envois / 15 min, 10 / jour ; 5 essais par code, puis
      blocage 30 min. Réglable par l'environnement.
    - Pays : **Cameroun seul** (+237), extensible par `REGISTRATION_COUNTRY_CODES`.
    - Décision 5 (R-51) : code sur le nouveau numéro **et** sur l'ancien ou l'email vérifié ;
      sinon le support contrôle l'identité et corrige dans l'admin. Compte de paiement jamais
      modifié. Sans SMS : confirmation par email seulement.
    - Décision 6 (R-52) : suppression après **30 jours**, compte désactivé tout de suite, se
      reconnecter annule. Refusée si une commande ou un reversement est en cours. Annonces
      archivées, sessions fermées, messages sous « Utilisateur supprimé », historique
      financier intact. L'effacement lui-même : SPEC-06 lot 2.
  - Ces décisions remplacent deux critères de la spec : « preuve de possession du numéro »
    devient « de l'email », et l'inscription sans email répond 400 au lieu de 201.
  - Découpage : lot 1 (connexion par email et limites), lot 2 (Google), lot 3 (numéro,
    suppression de compte, WebSocket).
  - [ ] Lot 1 — R-45 à R-50, R-54, R-55 (branche `feat/spec-05-lot1-email-auth`).
    - [x] Code (2026-12-24). `DEBUG=False pytest` : 593 passed, dont 34 nouveaux (27 échouaient avant
      correctif) ; `ruff` et `black` propres. Exécuté sous Windows avec un faux Redis et un
      hachage de mot de passe rapide : la CI reste la référence. Migrations jouées depuis zéro,
      puis en retour arrière.
      - Codes (R-47, R-48) : limites par destinataire, tous usages confondus pour les envois ;
        empreinte du code et non le code dans Redis ; usage unique ; 429 avec `Retry-After`.
        S'applique aussi aux comptes de paiement. Même réponse que le compte existe ou non.
      - Inscription (R-49, R-50) : compte inactif (`registration_pending`, migration
        `users/0009`) jusqu'au premier code juste ; purge horaire après 24 h. Non vérifié, il
        ne réserve ni email ni numéro. Un compte désactivé par le staff ne se réactive pas.
        Numéro déjà pris : 400 (c'était une erreur 500).
      - Adresse du client (R-45, R-46) : `NUM_PROXIES = 2`. Les abonnés d'un même opérateur
        partagent alors vraiment un compteur : `anon` passe de 100/jour à 1000/heure, et les
        routes de connexion à 30/min par adresse.
      - Changement d'email (R-54) : code sur la nouvelle adresse, alerte à l'ancienne.
      - Emails en minuscules, comptes existants compris. Deux comptes qui ne différaient que
        par la casse sont laissés tels quels et listés par la migration.
    - **Changements de contrat pour l'app Flutter** :
      - `POST /api/otp-request/` et `/otp-verify/` : `email` obligatoire, `phone_number` ignoré.
      - `POST /api/register/` : `email` obligatoire, numéro en +237 ; le compte ne sert
        qu'après `otp-verify`.
      - `otp-verify` répond 400 au lieu de 404 si aucun compte ne correspond.
      - `PATCH /api/me/` ignore `email` : `POST /api/me/email/change/` `{email}` puis
        `POST /api/me/email/confirm/` `{email, otp_code}`.
      - 429 à afficher avec le délai `Retry-After` sur toutes ces routes.
    - [ ] Avant le merge : `EMAIL_HOST` et `EMAIL_*` renseignés en staging, sinon plus
      personne ne se connecte (avertissement `users.W001` au démarrage).
    - [ ] Avant le merge : écrans de connexion et d'inscription Flutter passés à l'email.
    - [ ] Après le déploiement sur staging : donner un email aux comptes qui n'en ont pas
      (`User.objects.filter(email__isnull=True)`), sinon ils ne peuvent plus se connecter.
    - [ ] Après le déploiement sur staging : comparer l'adresse vue par Django à l'adresse
      réelle (`NUM_PROXIES`), puis mesurer le nombre d'utilisateurs par adresse. La zone nginx
      `auth_zone` (10 requêtes/min par adresse, `token/refresh` compris) n'a pas été touchée :
      c'est désormais la limite la plus basse pour les abonnés mobiles.
  - [ ] Lot 2 — connexion avec Google. Il faut les identifiants client Google (Android, iOS,
    web).
  - [ ] Lot 3 — R-51, R-52, R-53 (branche `feat/spec-05-lot3-account`, après
    `feat/spec-02-payout-email-code`).
    - [x] Code (2026-12-24). `DEBUG=False pytest` : 623 passed, dont 25 nouveaux (23 des
      24 premiers échouaient avant correctif, et le test de simultanéité échoue sans le
      verrou) ; `ruff` et `black` propres. Mêmes réserves que le lot 1 (faux Redis, canal
      WebSocket en mémoire). Migrations jouées depuis zéro, puis en retour arrière.
      - Numéro (R-51) : code envoyé à l'email du membre, propre au numéro demandé. Compte de
        paiement inchangé. Quand les SMS seront là, ajouter le code sur le nouveau numéro
        (décision 5).
      - Suppression (R-52) : compte désactivé et sessions fermées tout de suite, email de
        confirmation, annulée en se reconnectant (migration `users/0011`). Refusée (409) si une
        commande, une livraison ou un paiement est en cours ; un reversement échoué compte,
        puisque l'argent est encore dû.
      - Annonces et offres d'emploi d'un membre inactif : **masquées et non commandables** au
        lieu d'être archivées, pour revenir telles quelles s'il annule. L'archivage se fera à
        l'effacement (SPEC-06 lot 2).
      - Trou fermé au passage : les annonces d'un compte désactivé par le staff restaient en
        vente. Le désactiver ferme maintenant aussi ses sessions et ses WebSockets.
      - WebSocket (R-53) : ticket à usage unique de 30 s ; membre inactif refusé, connexion
        ouverte coupée. nginx ne journalise plus les paramètres d'URL de `/ws/`.
    - Fichiers hors de la liste de la spec, nécessaires : `common/websocket.py`, et la règle
      « membre actif » dans `marketplace/`, `jobs/`, `companies/`, `logistics/`,
      `notifications/tasks.py`.
    - **Changements de contrat pour l'app Flutter** :
      - WebSocket : `POST /api/ws-ticket/` puis `/ws/...?ticket=<ticket>`, un nouveau ticket à
        chaque connexion. `?token=<jeton>` n'est **plus accepté**. Code de fermeture 4001 :
        session terminée, ne pas se reconnecter en boucle.
      - `POST /api/me/phone/change/` `{phone_number}` puis `POST /api/me/phone/confirm/`
        `{phone_number, otp_code}` ; le code arrive par email.
      - `POST /api/me/delete/` : 200 avec `deletion_date`, ou 409 avec `orders`, `deliveries` et
        `payouts`. `otp-verify` renvoie `deletion_cancelled`.
    - [ ] Avant le merge : écrans Flutter (chat et suivi compris) passés aux tickets.
    - [ ] Avant le merge : `nginx -t` sur le VPS (configuration modifiée, non testée ici).
    - [ ] Avant la publication sur Google Play : page web publique expliquant la suppression
      (il faut l'adresse de contact du support), et effacement réel après 30 jours, à coder dans
      **SPEC-06 lot 2**. Jusque-là, un compte supprimé reste seulement désactivé.
  - Comptes de paiement : vérifiés par email en attendant les SMS (voir SPEC-02, décision 1).
  - Relevé pendant le lot 1, hors scope :
    - N'importe qui peut bloquer 30 min la connexion d'un email en entrant 5 codes faux
      (conséquence de la décision 4). La connexion Google offrira une autre entrée.
    - Un numéro non vérifié peut être celui d'un autre : son titulaire ne peut alors plus
      s'inscrire avec. Le support corrige dans l'admin (`change_identity`).
    - `SMS_BACKEND=console` écrit les codes SMS dans les logs, y compris hors DEBUG (sans
      effet tant que tout part par email).
    - django-axes bloque par adresse IP et n'est pas réglé pour les proxys : à vérifier, un
      blocage de l'admin pourrait toucher tout le monde.
- [ ] SPEC-06 — Données personnelles et conformité (P0 lot 1 : CV publics)
  - Décision 1 (stockage des CV, R-56), tranchée par le développeur (2026-12-08) : **bucket
    privé compatible S3 + URL signée de 5 min** renvoyée par
    `GET /job-applications/{id}/cv/` après contrôle d'accès. Fournisseur : **Cloudflare
    R2** (corrigé par le développeur le 2026-12-08, B2 initialement noté par erreur : R2 est
    déjà en place pour les sauvegardes de SPEC-08). Même compte R2, mais **bucket dédié aux
    CV et jeton propre** limité à ce bucket : le jeton du conteneur `web` ne doit pas pouvoir
    supprimer les sauvegardes. Tout compatible S3 reste utilisable par variables
    d'environnement.
  - Question ouverte #5 (R-59) : **aucun S3 configuré** en staging ni en prod ; les CV
    existants, s'il y en a, sont sur le volume `media` du VPS.
  - Décisions 2, 3, 4 (lots 2 et 3) : à trancher.
  - [ ] Lot 1 — R-56, R-59 (branche `feat/spec-06-lot1-private-cv`).
    - [x] Code (2026-12-08). `DEBUG=False pytest` : 357 passed, dont 23 nouveaux dans
      `jobs/test_spec06_private_cv.py` (20 échouent sans le correctif, les 3 autres sont des
      non-régressions) ; `ruff` et `black` propres ; `makemigrations --check` sans
      changement.
      - Stockage `STORAGES["private"]` : bucket S3 privé (`PRIVATE_STORAGE_*`), URL
        présignée de `PRIVATE_FILE_URL_TTL_SECONDS` (300 s). Sans bucket (dev, tests) :
        `jobs.storage.PrivateFileSystemStorage`, dossier `private_media/` hors de
        `MEDIA_ROOT`, servi par `/api/private-files/<jeton>/` (jeton signé, même durée).
        Contrat d'API identique dans les deux cas.
      - `JobApplication.cv_file` sur ce stockage (migration `0005`, état seulement, aucun
        changement de schéma).
      - API : `cv_file` en écriture seule, remplacé dans la représentation par `has_cv`.
        `GET /api/job-applications/{id}/cv/` (candidat ou recruteur de l'offre, sinon 403 ;
        anonyme 401 ; sans CV 404) renvoie `{"url", "expires_in"}` en `no-store`. Du JSON
        plutôt qu'une redirection : le client ne doit pas renvoyer son `Authorization` au
        bucket. **Changement de contrat pour le frontend** : il ne doit plus lire
        `cv_file`, mais appeler cet endpoint puis ouvrir `url` sans en-tête d'auth.
      - Check `jobs.E001` : hors `DEBUG`, `migrate` échoue au démarrage sans bucket privé
        (le dossier local n'est sur aucun volume ni dans les sauvegardes).
      - nginx prod et staging : `location ^~ /media/cvs/ { return 404; }`. Vérifié sur un
        conteneur nginx : 404 sur `/media/cvs/…` (y compris encodé `%63vs` et par `../`),
        200 sur le reste de `/media/`.
      - `manage.py migrate_cvs_to_private_storage` (`--dry-run`, `--delete-source`,
        `--purge-orphans`) : copie idempotente du volume vers le bucket, suppression de
        l'original seulement si la copie a la même taille.
      - Vérifié contre un serveur compatible S3 local (`rclone serve s3`) : upload dans le
        bucket, URL présignée 200, URL non signée refusée, signature altérée 403, pas
        d'écrasement d'un CV de même nom.
    - Fichiers hors de la liste de la spec (signalés) : `jobs/storage.py`,
      `jobs/checks.py`, `jobs/apps.py`, `jobs/permissions.py`, `jobs/urls.py`,
      `conftest.py` (stockage privé isolé dans un tmp par test, jamais le vrai bucket même
      si le `.env` local le renseigne), `.env.example`, `.gitignore` (`private_media/`).
    - [ ] Avant le merge, dans le `.env` de **staging et prod** (sinon `jobs.E001` bloque
      `migrate` et le conteneur `web` ne démarre pas) :
      - Bucket R2 **dédié aux CV** (un par environnement, ex. `sentaa-cvs` et
        `sentaa-cvs-staging`), distinct de celui des sauvegardes, sans accès public ni
        domaine personnalisé ; jeton API « Object Read & Write » limité à ce bucket.
        `PRIVATE_STORAGE_ENDPOINT_URL=https://<account-id>.r2.cloudflarestorage.com`,
        `PRIVATE_STORAGE_REGION_NAME=auto` (défaut). Renseigner `PRIVATE_STORAGE_BUCKET_NAME`, `PRIVATE_STORAGE_ENDPOINT_URL`,
        `PRIVATE_STORAGE_REGION_NAME`, `PRIVATE_STORAGE_ACCESS_KEY_ID`,
        `PRIVATE_STORAGE_SECRET_ACCESS_KEY`.
      - Frontend mis à jour (lecture du CV via `/cv/`), sinon le bouton « Voir le CV »
        casse.
    - [ ] Après le déploiement : `docker compose exec web python manage.py
      migrate_cvs_to_private_storage --dry-run`, puis sans option, puis
      `--delete-source --purge-orphans` ; vérifier `curl -I
      https://api.sentaa.net/media/cvs/<un-ancien-cv>` ⇒ 404 (critère 1) et télécharger un
      CV depuis l'app avec un compte recruteur (critère 2).
  - Relevé pendant le lot 1, hors scope :
    - Les CV sur R2 ne sont plus dans l'archive `media` de `pgbackup` (SPEC-08) : leur
      durabilité repose sur R2 seul. Une copie vers le bucket de sauvegarde
      (`rclone sync`) est possible si on veut aussi les protéger d'une suppression
      accidentelle — à décider avec les durées de conservation (décision 2).
    - Remplacer ou supprimer une candidature (ou supprimer l'offre, en cascade) laisse le
      CV dans le bucket : aucun nettoyage du fichier. À traiter avec l'anonymisation
      (lot 2) et la purge selon les durées de conservation (décision 2).
    - `JobApplicationViewSet` expose `update`/`destroy` sans permission objet explicite
      (protégé seulement par `get_queryset`) : un recruteur peut modifier le `message`
      d'une candidature à ses offres. Règle #4 — à rattacher à SPEC-04 lot 2.
    - `JobApplication` n'a pas d'`ordering` : la liste paginée lève
      `UnorderedObjectListWarning` (SPEC-09).
    - Le `.env` local du développeur a `PAYMENT_PROVIDER=kpay` sans `KPAY_ENABLED` : toute
      commande `manage.py` échoue sur `escrow.E001` (attendu depuis SPEC-03 lot 1).
- [ ] SPEC-07 — Ledger et économie (P1)
- [ ] SPEC-08 — Exploitation et plateforme (P0 lot 1 : sauvegardes, Sentry)
  - Décisions tranchées par le développeur (2026-12-02), pour le lot 1 :
    - Décision 1 (cible des sauvegardes) : **Cloudflare R2** (offre gratuite de 10 Go, sans
      frais de sortie), chiffrement côté client. Tout fournisseur compatible S3 reste
      utilisable en changeant les variables `BACKUP_S3_*`.
    - Décision 2 (RPO/RTO) : **RPO 24 h** (MVP) avec un `pg_dump` quotidien ; fréquence et
      rétention configurables par variables d'environnement. **RTO 1 h**.
    - Décision 5 (monitoring) : **Sentry SaaS** (erreurs Django et Celery) + **Better Stack**
      (uptime sur `/healthz`, heartbeat des sauvegardes), alertes **par email**, pas d'appel
      téléphonique.
    - Décisions 3 et 4 (base managée, VPS de staging séparé) : à trancher pour le lot 2.
  - [ ] Lot 1 — R-77, R-78 (branche `feat/spec-08-lot1-ops`).
    - [x] Code (2026-12-02). `pytest` : 280 passed (32 nouveaux dans
      `back_sentaa/test_operations.py`) ; `ruff` et `black` propres.
      - `/healthz` (base, Redis, battement Celery planifié chaque minute, panne déclarée
        au-delà de `HEALTHZ_CELERY_MAX_AGE_SECONDS`, 300 s par défaut) pour Better Stack ;
        `/healthz/live` (base, Redis) pour le healthcheck Docker de `web`, toutes les 30 s.
        Celery est exclu de la sonde Docker : les workers attendent que `web` soit sain
        (`depends_on`), l'inclure bloquerait leur redémarrage. Les deux sondes sont
        exemptées de la redirection HTTPS (sinon curl prend le 301 pour un succès).
      - Sentry (`back_sentaa/observability.py`, `sentry-sdk` 2.75.0) : Django, Celery, logs
        `ERROR`. `send_default_pii` est déprécié dans cette version du SDK : remplacé par
        `data_collection` (aucun utilisateur, cookie ni corps de requête) ; numéros de
        téléphone masqués dans tout l'événement.
      - Conteneur `pgbackup` (prod) : `pg_dump` + archive `media` chiffrés avec age (clé
        publique seule sur le VPS), envoi rclone, rétention, heartbeat Better Stack.
        `restore.sh` sert au test mensuel (`scripts/restore-test.sh`) comme à la reprise
        après sinistre. Procédures dans `deploy/README.md`.
      - Vérifié en local avec un serveur S3 de test (`rclone serve s3`) : sauvegarde,
        déclenchement cron, échec sur mot de passe faux (pas de fichier partiel), test de
        restauration complet en 12 s, échec sur clé age erronée et sur sauvegarde trop
        ancienne.
    - [ ] Mise en service (développeur), variables dans le `.env` de prod **avant** le merge
      sur `main`.
      - [x] Bucket R2 `sentaaa-bucket` + 2 jetons, vérifiés par
        `scripts/check-backup-token.sh` (écriture/suppression et lecture seule).
      - [x] Clés age et projet Sentry `sentaa-backend`.
      - [x] 2 alertes Sentry et moniteur Better Stack sur `/healthz`, testés (2026-12-04,
        développeur).
      - [ ] Prod (pas encore lancée) : `.env` (`SENTRY_DSN`, `BACKUP_*`) et heartbeat de
        sauvegarde.
    - [ ] Critères d'acceptation sur l'infra réelle.
      - [x] Test de restauration chronométré depuis R2, sur les données de **staging**
        (2026-12-04) : sauvegarde `20261204T122313Z` restaurée en 26 s (RTO visé : 60 min),
        75 migrations, tables principales et archive médias lisibles. Sauvegarde lancée à la
        main (`pgbackup` n'est planifié qu'en prod).
      - [ ] Exception de vue et de tâche visibles dans Sentry.
      - [x] Worker arrêté ⇒ alerte Better Stack en moins de 10 min (staging, 2026-12-04,
        développeur).
      - [ ] Prod : première sauvegarde planifiée et test de restauration.
- [ ] SPEC-09 — Performance, produit, qualité (P1/P2)
