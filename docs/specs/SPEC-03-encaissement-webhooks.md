# SPEC-03 — Encaissement et webhooks

**Priorité** : P0 · **Remarques** : R-23, R-24, R-25, R-26, R-27, R-28, R-29, R-65 ·
**Dépendances** : aucune pour le lot 1 ; le lot 2 (extraction en service) précède
idéalement SPEC-01.

## Contexte

La collecte est la partie la plus mûre du backend (PR 7, PR 8). Restent des défauts
ponctuels, dont trois peuvent faire perdre la trace d'un paiement réel :

- **R-23** : `_resolve_stale_pending` (`escrow/views.py:108-118`) clôture une collecte en
  `failed` quand le fournisseur est **injoignable**, contrairement à sa propre docstring. Si
  le paiement avait réussi, le webhook tardif est ignoré (`status != "pending"`) et la
  réconciliation ne le voit plus : argent encaissé, commande non créditée, l'acheteur repaie.
- **R-24** : signature webhook vérifiée seulement si le secret est configuré (fail-open).
- **R-26** : le dispatch des coursiers (Redis channel layer) s'exécute **dans** la transaction
  du webhook ; une panne Redis annule le crédit du paiement.

## Objectif

Aucun paiement réellement encaissé ne peut rester non crédité ; un webhook non signé est
toujours refusé en production ; aucun effet de bord non financier ne peut faire échouer le
crédit.

## Décisions à trancher

1. Montant reçu **supérieur** à `total_amount` (possible en mode page hébergée ?) : créditer
   et rembourser l'excédent, ou bloquer en revue manuelle ? Montant **inférieur** : `failed`
   + remboursement ?
2. Arrondi XAF (R-28) : arrondir `service_fee` et `shipping_fee` à l'entier supérieur,
   inférieur, ou au plus proche ? (Impacte la marge, voir SPEC-07.)

## Conception proposée

### Lot 1 — correctifs ciblés (petits, P0)

1. **R-23** : sur `PaymentProviderError`, `_resolve_stale_pending` laisse la ligne `pending`
   et renvoie une réponse « paiement en cours de vérification, réessayez » (409 ou 202). Le
   slot reste occupé jusqu'à ce que la réconciliation tranche avec une vraie réponse
   fournisseur. Le cas « aucune `provider_reference` » reste `failed` (aucun appel n'a
   abouti côté fournisseur).
2. **R-24** : au démarrage, si `DEBUG=False` et que le secret du fournisseur actif est vide ⇒
   `ImproperlyConfigured` (system check Django dédié). `_signature_ok` renvoie `False` si le
   secret est vide hors `DEBUG`.
3. **R-26** : `on_order_paid` enregistre la création de la `Delivery` dans la transaction
   (donnée), mais `notify_nearby_couriers` passe par `transaction.on_commit` + tâche Celery.
   Le crédit ne dépend plus que de Postgres.
4. **R-25** : `location = /api/kpay-webhook/` dans `nginx/nginx.conf`, alignée sur celle de
   NotchPay (zone `webhook_zone`), et filtrage par IP source si KPay publie ses IP.
5. **R-27** : `ProviderResult` expose `amount` et `currency` (normalisés par chaque client) ;
   `apply_verified_collect_result` compare à `txn.amount` / `XAF` avant de créditer ;
   écart ⇒ décision 1, log `ERROR` + alerte.
6. **R-28** : montants envoyés aux fournisseurs via une fonction unique
   `to_xaf_units(Decimal) -> int` qui **refuse** un montant non entier (au lieu de tronquer) ;
   `total_amount` arrondi à la création de la commande selon la décision 2.

### Lot 2 — extraction en service (R-65)

Déplacer `_reserve_collect_slot`, `_resolve_stale_pending` et l'orchestration
d'`initiate_payment` dans `escrow/services/collect.py` (`CollectService.start(order, ...)`).
La vue ne fait plus que permission, validation, appel au service, sérialisation. Aucun
changement de comportement : les tests existants doivent passer sans modification.

### R-29 (suivi)

Exposer un champ `initializing: true` tant que `provider_reference` est vide, pour que le
frontend sache réessayer plutôt que d'afficher un paiement incomplet.

## Fichiers concernés

`escrow/views.py`, `escrow/services/collect.py`, `escrow/services/delivery_hooks.py`,
`escrow/services/providers/*`, `logistics/services.py`, `escrow/checks.py` (nouveau, system
check), `escrow/apps.py`, `nginx/nginx.conf`, `back_sentaa/settings.py`, tests `escrow/`,
`logistics/`.

## Hors scope

Remboursement de l'excédent ou du paiement tardif (mécanisme : SPEC-02 ; décision : SPEC-01).

## Critères d'acceptation

- [ ] Fournisseur injoignable pendant `_resolve_stale_pending` ⇒ ligne toujours `pending`.
- [ ] `manage.py check --deploy` échoue en prod sans secret webhook.
- [ ] Channel layer qui lève une exception ⇒ paiement crédité malgré tout, dispatch relancé.
- [ ] Montant vérifié ≠ montant attendu ⇒ pas de `paid_escrow`.
- [ ] Le lot 2 ne modifie aucun test existant.
- [ ] Revue `escrow-reviewer` : APPROUVÉ.

## Tests exigés (doivent échouer avant le correctif)

- `verify_payment` lève `PaymentProviderError` sur une collecte périmée ⇒ statut `pending`.
- Webhook sans signature avec secret vide et `DEBUG=False` ⇒ 401.
- `group_send` mocké qui lève ⇒ commande `paid_escrow`.
- Webhook dont `verify_payment` renvoie un montant inférieur ⇒ commande `pending`.
- `to_xaf_units(Decimal("1030.50"))` ⇒ erreur, jamais `1030`.

## Migration et risques

- Le check de démarrage peut bloquer un déploiement si le secret manque réellement : le
  vérifier dans les `.env` du VPS **avant** de merger.
- Vérifier dans la doc KPay et NotchPay le nom exact des champs montant/devise de
  `verify_payment` ; un mauvais nom rejetterait tous les paiements (même leçon qu'en PR 7).
  Prévoir un mode « log seulement » pendant une semaine avant le blocage.
