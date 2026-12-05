# SPEC-07 — Ledger et économie de la plateforme

**Priorité** : P1 · **Remarques** : R-60, R-61, R-62, R-63, R-64 · **Dépendances** :
SPEC-01 et SPEC-02 (qui fixent les mouvements à comptabiliser), SPEC-03 (montants XAF
entiers).

## Contexte

L'argent transite par le compte marchand de l'agrégateur (KPay, NotchPay). Sentaa n'a pas de
vue comptable propre :

- `PaymentTransaction` mélange journal d'appels fournisseur, machine à états et grand livre
  (R-62) ;
- aucun solde n'est calculable de façon fiable (fonds séquestrés, dû vendeurs, dû coursiers,
  revenu plateforme) ;
- rien ne compare ces montants au solde réel chez le fournisseur (R-63) ;
- les frais des fournisseurs ne sont pas modélisés (R-61), et la commission est prélevée des
  deux côtés sans que ce soit documenté comme un choix (R-60).

## Objectif

À tout instant, savoir combien Sentaa doit à qui, combien elle a gagné, et détecter en moins
de 24 h tout écart avec le solde fournisseur.

## Décisions à trancher

1. **Commission (R-60)** : 3 % acheteur + 3 % vendeur (actuel, 6 % au total) est-il voulu ?
   Sinon : qui paie, et combien ? Afficher la commission à l'acheteur avant paiement ?
2. **Frais fournisseurs (R-61)** : frais d'encaissement et de reversement réels de KPay et
   NotchPay (à récupérer dans les contrats/dashboards) ; absorbés par Sentaa ou répercutés ?
3. **Livraison (R-64)** : barème actuel (500 XAF + 100 XAF/km à vol d'oiseau) — garder,
   passer à des zones (quartiers/villes), ou utiliser une distance routière (API de routage,
   coût à évaluer) ? Plafond ?
4. **Rapprochement** : le fournisseur expose-t-il une API de solde et de relevé ? Sinon,
   import manuel du relevé CSV.

## Conception proposée

### Ledger en partie double (R-62)

Modèles `LedgerAccount` (ex. `escrow_held`, `seller_payable:{user}`,
`courier_payable:{user}`, `platform_revenue`, `provider_fees`, `provider_cash:{provider}`)
et `LedgerEntry` (lignes équilibrées par écriture, `Decimal`, immuables, `PROTECT`,
référence à la commande / au paiement / au `Payout`, clé d'idempotence unique par
écriture).

Écritures générées **uniquement** par `OrderLifecycleService` et le service de reversement,
dans la même transaction que la transition :

| Événement | Débit | Crédit |
|---|---|---|
| Collecte confirmée | `provider_cash` | `escrow_held` |
| Commande clôturée | `escrow_held` | `seller_payable`, `courier_payable`, `platform_revenue` |
| Reversement exécuté | `seller_payable` / `courier_payable` | `provider_cash` |
| Frais fournisseur | `provider_fees` | `provider_cash` |
| Remboursement | `escrow_held` | `provider_cash` |

Invariant testé : la somme de chaque écriture est nulle ; aucune mise à jour ni suppression
de `LedgerEntry` (correction = écriture inverse).

`PaymentTransaction.is_success` supprimé (redondant avec `status`).

### Rapprochement quotidien (R-63)

Tâche Celery : solde `provider_cash:{provider}` du ledger comparé au solde fournisseur
(API ou import) ; écart > seuil ⇒ alerte (SPEC-08). Rapport consultable dans l'admin.

### Tableau de bord

Le dashboard admin (`back_sentaa/dashboard.py`) lit les soldes du ledger plutôt que de
recalculer à partir des commandes.

## Fichiers concernés

Nouvelle app `ledger/` (modèles, service d'écriture, admin en lecture seule, tâche de
rapprochement), `escrow/services/order_lifecycle.py`, `escrow/services/payouts.py`,
`escrow/serializers.py` (commission et barème selon décisions), `back_sentaa/dashboard.py`,
`back_sentaa/settings.py`, migrations, tests.

## Hors scope

La comptabilité légale (export vers un logiciel comptable) : à prévoir ensuite à partir du
ledger.

## Critères d'acceptation

- [ ] Chaque commande `completed` a des écritures équilibrées correspondant exactement à
      `total_amount`.
- [ ] Les soldes `seller_payable` et `courier_payable` sont nuls une fois tous les
      reversements exécutés.
- [ ] Un écart simulé avec le solde fournisseur déclenche une alerte.
- [ ] La commission appliquée correspond à la décision 1, documentée.
- [ ] Revue `escrow-reviewer` : APPROUVÉ.

## Tests exigés (doivent échouer avant le correctif)

- Écriture déséquilibrée ⇒ refusée.
- Modification ou suppression d'une `LedgerEntry` ⇒ refusée.
- Double clôture concurrente ⇒ une seule série d'écritures (clé d'idempotence).
- Rapprochement avec écart ⇒ alerte ; sans écart ⇒ aucune alerte.

## Migration et risques

- Reprise de l'historique : générer les écritures des commandes existantes à partir de
  `PaymentTransaction`, puis vérifier le solde obtenu contre le solde fournisseur réel avant
  d'activer le rapprochement automatique.
