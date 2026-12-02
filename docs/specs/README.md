# Specs — suite de la revue backend de décembre 2026

Source : [`docs/REVUE_BACKEND_2026-12.md`](../REVUE_BACKEND_2026-12.md). Chaque spec regroupe
des remarques `R-xx` de la revue et se livre en une ou plusieurs PR indépendantes.

Les règles de `CLAUDE.md` et `.claude/rules/` s'appliquent à toutes les specs :
argent en `Decimal`, opérations sur les fonds atomiques et idempotentes (contrainte
unique), un seul chemin de clôture, permissions objet, pas de DELETE sur le journal, et un
test qui échoue sans le correctif pour tout changement escrow, logistique, authentification
ou permission. Les **décisions marquées « à trancher »** dans chaque spec relèvent du
développeur : un agent ne les tranche jamais seul.

## Index

| Spec | Sujet | Priorité max | Décisions produit bloquantes |
|---|---|---|---|
| [SPEC-01](SPEC-01-cycle-de-vie-commande.md) | Cycle de vie de la commande et sorties d'escrow | P0 | Oui (délais, litiges, remboursement) |
| [SPEC-02](SPEC-02-reversements.md) | Reversements fiables | P0 | Partielles (compte de paiement) |
| [SPEC-03](SPEC-03-encaissement-webhooks.md) | Encaissement et webhooks | P0 | Non |
| [SPEC-04](SPEC-04-integrite-autorisations.md) | Intégrité et autorisations | P0 | Non |
| [SPEC-05](SPEC-05-authentification.md) | Authentification et compte | P1 | Oui (canal OTP, suppression) |
| [SPEC-06](SPEC-06-donnees-personnelles.md) | Données personnelles et conformité | P0 | Oui (juridique) |
| [SPEC-07](SPEC-07-ledger-economie.md) | Ledger et économie | P1 | Oui (commission, frais) |
| [SPEC-08](SPEC-08-exploitation.md) | Exploitation et plateforme | P0 | Non |
| [SPEC-09](SPEC-09-performance-produit.md) | Performance, produit, qualité | P1 | Partielles (modération) |

## Ordre d'exécution (séquentiel)

Une spec à la fois, chacune sur sa branche partant de `dev`, mergée (tests verts) avant
de commencer la suivante. Classé par priorité, puis par dépendances, puis par effort.
« Décisions » = points de la section « Décisions à trancher » de la spec, à consigner dans
`REFACTOR_PLAN.md` **avant** de lancer l'étape.

| # | Étape | Modèle (effort) | Décisions requises avant | Pourquoi à cette place |
|---|---|---|---|---|
| 1 | SPEC-04 lot 1 — plus d'update sur `Order` (R-03, R-04, R-05) | Opus 5.5 (medium) | aucune (décision 1 : recommandation par défaut) | Faille la plus grave, correctif le plus petit |
| 2 | SPEC-08 lot 1 — sauvegardes testées, Sentry, `/healthz` | Sonnet 5.5 (high) | 1, 2, 5 | Filet de sécurité avant toute migration du schéma financier ; Sentry reçoit ensuite les alertes de SPEC-02/03/07 |
| 3 | SPEC-03 lots 1 puis 2 — webhooks, encaissement, extraction en service | Opus 5.5 (high) ; lot 2 Sonnet 5.5 | 1, 2 | Paiements réels perdus de vue (R-23, R-24, R-26) ; le lot 2 simplifie SPEC-02 et SPEC-01 |
| 4 | SPEC-06 lot 1 — CV hors de `/media/` public | Sonnet 5.5 (high) | 1 | Fuite de données active, correctif isolé |
| 5 | SPEC-02 — reversements fiables, compte de paiement | Opus 5.5 (xhigh) | 1 à 5 | Prérequis de SPEC-01 (le remboursement réutilise le mécanisme) |
| 6 | SPEC-01 — cycle de vie, sorties d'escrow | Fable 5.2 (high) | 1 à 8 | La plus lourde ; dépend de 1 et 5 |
| 7 | SPEC-04 lot 2 — autorisations jobs, chat, marketplace, admin | Sonnet 5.5 (high) | 2, 3, 4 | Failles confirmées par test, correctifs simples |
| 8 | SPEC-05 — authentification et compte | Opus 5.5 (high) | 1 à 6 | Réutilise la vérification OTP du compte de paiement (étape 5) |
| 9 | SPEC-06 lots 2 et 3 — anonymisation, registre des traitements | Opus 5.5 (high) | 2, 3 (+ avis juridique) | Dépend de l'endpoint de suppression (étape 8) et des modèles `Payout` (étape 5) |
| 10 | SPEC-08 lots 2 et 3 — Django 5.2 LTS, dépendances, déploiement | Sonnet 5.5 (high) | 3, 4 | Montée de version seule, une fois les gros chantiers mergés |
| 11 | SPEC-07 — ledger, rapprochement, économie | Fable 5.2 (high) | 1 à 4 | Comptabilise les mouvements fixés par les étapes 5 et 6 |
| 12 | SPEC-09 — performance, modération, produit (modération en premier) | Sonnet 5.5 (medium) ; Haiku 5.5 pour R-74/R-84/R-85 | 1 à 5 | Pas de perte d'argent ; la modération reste à faire avant une forte croissance |

**Jalon d'ouverture au public** : après l'étape 6, tous les P0 de code sont traités. Il reste
deux prérequis hors code : les avis juridiques de SPEC-06 (décisions 3 et 4 : données
personnelles, détention de fonds de tiers) et une restauration de sauvegarde réussie
(étape 2).

**Décisions produit** : les regrouper en une seule séance pendant les étapes 1 à 4 évite de
bloquer les étapes 5, 6 et 8, qui en dépendent le plus.

**Revue** : `escrow-reviewer` (`model: inherit`) après les étapes 1, 3, 5, 6 et 11 — garder la
session sur Opus 5.5 ou Fable 5.2 pour ces étapes.

## Format d'une spec

Contexte → remarques couvertes → objectif → décisions à trancher → conception proposée →
fichiers concernés (scope autorisé) → hors scope → critères d'acceptation → tests exigés →
migration et risques.
