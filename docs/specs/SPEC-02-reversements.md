# SPEC-02 — Reversements fiables (vendeur, coursier, remboursement)

**Priorité** : P0 · **Remarques** : R-11, R-15, R-16, R-17, R-18, R-19, R-20, R-21, R-22 ·
**Prérequis de** : SPEC-01 (remboursement), SPEC-07 (ledger).

## Contexte

PR 3 et PR 5 ont rendu les reversements idempotents (clés `release:{order}`,
`courier_payout:{delivery}`) et PR 5 a ajouté une réconciliation. Restent trois défauts
structurels :

1. **Fenêtre de crash** (R-15, R-16) : le statut est commité, puis le reversement est
   appelé hors transaction. Si le process meurt entre les deux, aucune ligne n'existe et
   rien ne relance — le vendeur ou le coursier n'est jamais payé, sans alerte.
2. **Ordre inversé** (R-17, R-18) : pour les reversements, on appelle le fournisseur
   **avant** d'écrire en base (l'inverse de la collecte depuis PR 8). Un crash après l'appel
   laisse un virement réel non tracé ; deux relances concurrentes déclenchent deux appels.
3. **Mauvaise destination** (R-19, R-20) : l'opérateur utilisé est celui de la collecte de
   l'acheteur ; le numéro est celui de l'inscription, jamais vérifié.

S'y ajoutent : paiement coursier orchestré depuis une vue (R-11), reversements `failed`
côté fournisseur jamais relancés (R-21), aucune alerte (R-22).

## Objectif

Un reversement est une **intention enregistrée** dans la même transaction que la décision
métier, puis exécutée de façon asynchrone, idempotente et observable, vers un **compte de
paiement vérifié** du bénéficiaire.

## Décisions à trancher

1. **Compte de paiement** : le vendeur/coursier déclare-t-il un numéro de reversement
   distinct de son numéro de connexion ? Vérification par OTP sur ce numéro (recommandé) ?
2. **Opérateur** : déclaré par l'utilisateur, ou déduit du préfixe (les plages MTN/Orange
   existent, mais la portabilité les rend peu fiables) ? Recommandation : déclaré + vérifié.
3. **Sans compte de paiement** : bloquer la publication d'annonce (vendeur) / l'approbation
   (coursier), ou bloquer seulement le reversement (fonds conservés jusqu'à saisie) ?
4. **Relance des `failed` fournisseur** (R-21) : relance automatique bornée avec une
   **nouvelle** clé (`release:{order}:attempt:{n}`), ou relance uniquement manuelle depuis
   l'admin ?
5. **Canal d'alerte** (R-22) : Sentry (SPEC-08), email staff, Slack/WhatsApp ?

## Conception proposée

### Modèle `Payout` (ou extension de `PaymentTransaction`)

Recommandation : modèle dédié `Payout`, séparé du journal d'appels fournisseur.

| Champ | Rôle |
|---|---|
| `order` (FK `PROTECT`) | commande source |
| `kind` | `seller` / `courier` / `refund` |
| `beneficiary` (FK `PROTECT`) | utilisateur payé |
| `payout_account` (FK `PROTECT`) | compte de paiement figé au moment de l'intention |
| `amount` (`Decimal`) | montant |
| `idempotency_key` (unique) | `release:{order}` / `courier_payout:{delivery}` / `refund:{order}` |
| `status` | `requested → submitted → succeeded` / `failed` / `cancelled` |
| `attempts`, `next_attempt_at`, `last_error` | exécution et relance |
| `provider`, `provider_reference` | trace fournisseur |

Les appels fournisseur restent tracés dans `PaymentTransaction` (lien vers le `Payout`).

### Flux

1. **Intention** : `complete_and_release` crée le `Payout(requested)` **dans** sa transaction
   (`select_for_update` sur la commande). Contrainte unique ⇒ impossible d'en créer deux. Le
   paiement du coursier quitte la vue logistique et passe dans
   `OrderLifecycleService.mark_delivered` (ou `complete_and_release`, selon SPEC-01 #6).
2. **Exécution** : `transaction.on_commit(lambda: execute_payout.delay(payout_id))`. La tâche
   verrouille le `Payout`, ne fait rien s'il n'est pas `requested`, passe `submitted`
   **avant** l'appel réseau (état persistant « appel en cours »), appelle le fournisseur avec
   la clé d'idempotence, puis enregistre `provider_reference`.
3. **Filet** : une tâche planifiée reprend tout `Payout` `requested` ancien (on_commit perdu,
   worker mort) et réconcilie les `submitted` via `verify_transfer`. Un `submitted` sans
   `provider_reference` (crash pendant l'appel) n'est **jamais** relancé automatiquement :
   vérification manuelle obligatoire, sauf si le fournisseur garantit l'idempotence par
   `externalId` (KPay : à confirmer dans sa doc).
4. **Alerte** : tout `Payout` en `failed` définitif ou bloqué au-delà d'un seuil ⇒ alerte
   (décision 5) + action admin « relancer » (nouvelle tentative tracée, réservée au staff
   avec permission dédiée).

### Compte de paiement

Modèle `PayoutAccount` (`user`, `operator` mtn/orange, `msisdn`, `verified_at`,
`is_default`). Ajout/modification ⇒ OTP sur ce numéro. Le reversement utilise **toujours** le
compte du bénéficiaire, jamais le canal de collecte de l'acheteur — sauf pour un
remboursement, qui retourne sur le moyen de paiement de l'acheteur.

### NotchPay

Transmettre la clé d'idempotence comme référence de transfert si l'API le permet (à
vérifier) ; sinon documenter que l'idempotence côté NotchPay repose uniquement sur l'état
`submitted`.

## Fichiers concernés

`escrow/models.py`, `escrow/services/payouts.py`, `escrow/services/order_lifecycle.py`,
`escrow/tasks.py`, `escrow/admin.py`, `escrow/services/providers/*`, `logistics/views.py`
(retrait de l'appel direct), `users/models.py` + endpoints compte de paiement,
`back_sentaa/settings.py` (beat), migrations, tests `escrow/`, `logistics/`, `users/`.

## Hors scope

Le ledger et les soldes (SPEC-07), la logique de remboursement métier (SPEC-01 : quand
rembourser ; ici : comment exécuter).

## Critères d'acceptation

- [ ] Aucun appel `initialize_transfer` hors de la tâche d'exécution.
- [ ] Tuer le process entre le commit de `completed` et l'exécution ⇒ le `Payout` existe en
      `requested` et le filet l'exécute.
- [ ] Deux exécutions concurrentes du même `Payout` ⇒ un seul appel fournisseur.
- [ ] Le reversement vendeur utilise l'opérateur et le numéro du compte de paiement du
      vendeur, quel que soit le moyen de paiement de l'acheteur.
- [ ] Un `Payout` bloqué ou échoué déclenche une alerte et est relançable depuis l'admin.
- [ ] Revue `escrow-reviewer` : APPROUVÉ.

## Tests exigés (doivent échouer avant le correctif)

- Exception simulée juste après le commit de `complete_and_release` ⇒ `Payout requested`
  présent.
- Double exécution concurrente ⇒ un seul appel au client mocké.
- Acheteur payé en MTN, vendeur avec compte Orange ⇒ transfert envoyé sur Orange.
- Vendeur sans compte de paiement ⇒ comportement de la décision 3.
- `submitted` sans `provider_reference` ⇒ pas de relance automatique.
- Relance admin par un staff sans la permission dédiée ⇒ refus.

## Migration et risques

- Migration des lignes `withdraw`/`courier_payout` existantes vers `Payout` (ou cohabitation
  le temps de vider les `pending`). Ne jamais réexécuter un reversement historique.
- Les vendeurs et coursiers existants n'ont pas de compte de paiement : campagne de saisie
  in-app avant l'activation du blocage.
