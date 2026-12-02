# SPEC-06 — Données personnelles et conformité

**Priorité** : P0 (lot 1 : CV), P1 (reste) · **Remarques** : R-52, R-56, R-57, R-58, R-59 ·
**Dépendances** : SPEC-05 pour l'endpoint de suppression de compte.

## Contexte

- **R-56** : nginx sert `/media/` publiquement (`nginx/nginx.prod.conf:50`, idem staging) et
  les CV (`jobs.JobApplication.cv_file`) vont sur le stockage par défaut quand S3 n'est pas
  configuré. Un CV contient nom, téléphone, parcours, parfois photo et adresse.
- Les pièces d'identité des coursiers sont, elles, correctement en accès restreint
  (Cloudinary `type=authenticated`, URLs signées) : c'est le modèle à suivre.
- **R-57 / R-58** : questions juridiques que le code ne peut pas trancher.

## Objectif

Aucune donnée personnelle n'est accessible sans autorisation ; chaque catégorie de données a
une base légale, une durée de conservation et une procédure de suppression ; les questions
réglementaires sont tranchées par un professionnel avant le lancement.

## Décisions à trancher

1. **Stockage des CV** : S3 (ou compatible) privé + URLs signées à durée courte (recommandé),
   ou fichiers servis par Django après contrôle d'accès (`X-Accel-Redirect` nginx) ?
2. **Durées de conservation** : CV (ex. 12 mois après la candidature), pièces d'identité
   coursier (durée d'activité + X), messages, journal financier (obligation comptable :
   l'anonymisation du titulaire n'efface pas les montants).
3. **Juridique (R-57)** : conformité à la loi camerounaise sur la protection des données
   personnelles (2024) — déclaration auprès de l'autorité compétente, consentement,
   transferts hors du pays (Cloudinary, Firebase, Twilio, S3 sont hors Cameroun). **À valider
   par un juriste.**
4. **Juridique (R-58)** : la détention de fonds de tiers en escrow sur le compte marchand de
   l'agrégateur relève-t-elle d'un agrément (COBAC/BEAC) ou est-elle couverte par celui de
   l'agrégateur ? **À valider par un juriste avant de détenir de l'argent réel à grande
   échelle.**

## Conception proposée

### Lot 1 — CV (R-56, R-59), P0

- `JobApplication.cv_file` sur un stockage privé dédié (`STORAGES["private"]`), jamais sur
  `default` public.
- Le serializer ne renvoie plus l'URL brute : action `GET /job-applications/{id}/cv/`,
  autorisée au candidat et au recruteur de l'offre, qui renvoie une URL signée (5 min) ou un
  `X-Accel-Redirect`.
- nginx : `location /media/cvs/ { deny all; }` en filet de sécurité immédiat, avant même la
  migration du stockage.
- Migration des CV existants du volume vers le stockage privé (script de management
  idempotent), puis purge du volume.
- Trancher la question ouverte #5 de `REFACTOR_PLAN.md` en vérifiant la config réelle du VPS.

### Lot 2 — anonymisation et suppression (R-52)

Service `anonymize_user(user)` : nom → « Utilisateur supprimé », téléphone et email →
valeurs uniques non routables, documents supprimés (Cloudinary + stockage privé),
`DeviceToken` supprimés, annonces archivées, messages conservés mais auteur anonymisé (ou
supprimés selon la décision 2). Le journal financier (`Order`, `PaymentTransaction`,
`Payout`) est conservé tel quel : seules les données d'identité sont effacées.

### Lot 3 — registre et politique

`docs/DONNEES_PERSONNELLES.md` : registre des traitements (donnée, finalité, base légale,
durée, sous-traitant, pays d'hébergement). Tâche Celery de purge selon les durées décidées.

## Fichiers concernés

`jobs/models.py`, `jobs/serializers.py`, `jobs/views.py`, `back_sentaa/settings.py`
(`STORAGES`), `nginx/nginx.prod.conf`, `nginx/nginx.staging.conf`, `users/services/`
(anonymisation), commande de management de migration des CV, tests `jobs/`, `users/`.

## Hors scope

L'endpoint de suppression et ses règles métier (SPEC-05) ; les décisions juridiques
elles-mêmes.

## Critères d'acceptation

- [ ] `curl https://api.sentaa.net/media/cvs/...` sans authentification ⇒ 403/404.
- [ ] Un recruteur ne peut télécharger que les CV des candidatures à ses propres offres.
- [ ] Après anonymisation, aucune donnée d'identité de l'utilisateur ne subsiste, et les
      totaux financiers sont inchangés.
- [ ] Les décisions juridiques 3 et 4 sont consignées (date, interlocuteur) dans
      `REFACTOR_PLAN.md`.

## Tests exigés (doivent échouer avant le correctif)

- Un recruteur A demande le CV d'une candidature à l'offre du recruteur B ⇒ 403.
- Utilisateur anonyme ⇒ 401 sur l'endpoint CV.
- La représentation d'une candidature ne contient plus d'URL publique.
- `anonymize_user` sur un vendeur avec commandes `completed` ⇒ commandes intactes, identité
  effacée.

## Migration et risques

- Les CV déjà téléchargés ou mis en cache (`Cache-Control: public`, 7 jours) ont pu être
  copiés : à mentionner si une notification aux personnes concernées est requise
  (décision 3).
