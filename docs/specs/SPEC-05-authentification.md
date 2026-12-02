# SPEC-05 — Authentification et compte

**Priorité** : P1 · **Remarques** : R-45, R-46, R-47, R-48, R-49, R-50, R-51, R-52, R-53,
R-54, R-55 · **Dépendances** : SPEC-02 (compte de paiement vérifié, même mécanique OTP),
SPEC-06 (anonymisation pour la suppression de compte).

## Contexte

L'authentification est entièrement par OTP (le mot de passe ne sert qu'à l'admin). PR 6 a
ajouté refresh, rotation, logout et la fin de l'énumération de comptes. Mais :

- le throttling repose sur l'IP, mal identifiée (R-45) et probablement partagée par beaucoup
  d'utilisateurs mobiles (R-46) ;
- rien ne limite les envois ni les essais **par numéro** (R-47, R-48) ;
- le numéro n'est jamais vérifié à l'inscription, alors qu'il reçoit les reversements
  (R-49), et l'OTP d'inscription part par un email facultatif (R-50) ;
- pas de changement de numéro (R-51) ni de suppression de compte (R-52).

## Objectif

Une inscription prouve la possession du numéro ; les abus sont limités par identifiant
(numéro/email) et non par IP ; un utilisateur peut changer de numéro et supprimer son
compte.

## Décisions à trancher

1. **Canal OTP** (R-55) : Twilio seul, agrégateur SMS local, OTP WhatsApp, ou cascade
   (WhatsApp puis SMS) ? Comparer coût par SMS, délivrabilité MTN/Orange, délai.
2. **Inscription** : création du compte **après** vérification de l'OTP SMS (recommandé :
   inscription en deux temps, compte inactif tant que non vérifié) ?
3. **Email** : reste facultatif ? Si oui, OTP de connexion par email seulement pour les
   comptes ayant un email vérifié.
4. **Limites** : nombre d'OTP par numéro et par heure/jour, nombre d'essais avant blocage,
   durée du blocage. Proposition : 3 envois / 15 min, 10 / jour ; 5 essais par code ; blocage
   30 min.
5. **Changement de numéro** : OTP sur l'ancien **et** le nouveau numéro ? Procédure de
   récupération si l'ancienne SIM est perdue (pièce d'identité au support) ?
6. **Suppression de compte** : délai de grâce ? Que deviennent annonces actives, commandes
   en cours (suppression refusée tant qu'une commande est vivante ?), messages ?

## Conception proposée

### Identification du client (R-45, R-46)

- `REST_FRAMEWORK["NUM_PROXIES"] = 2` (gateway puis nginx interne) — à valider en lisant
  l'en-tête réellement reçu en staging.
- Throttles anonymes appliqués **par identifiant** pour les vues OTP (clé = numéro normalisé
  E.164 ou email), en plus d'un plafond IP large (pour l'abus de masse, pas pour l'usage
  normal).
- Relever `anon` et `auth_zone` nginx à une valeur compatible avec le NAT des opérateurs ;
  mesurer en staging (nombre d'utilisateurs par IP source) avant de fixer.

### OTP (R-47, R-48)

- Stockage : clé `otp:{identifier}` → `{code_hash, attempts, created_at}` (hash, pas le code
  en clair dans Redis).
- Vérification : incrément atomique des essais ; au-delà du seuil, invalidation du code et
  blocage de l'identifiant.
- Envoi : compteur `otp_sent:{identifier}` avec fenêtres glissantes ; réponse générique
  (pas d'énumération).

### Inscription (R-49, R-50)

`register` ⇒ compte `is_active=False` + OTP **SMS** sur le numéro ; `otp-verify` active le
compte et renvoie les jetons. Plus jamais de `str(user.email)`. Nettoyage des comptes
inactifs non vérifiés après 24 h.

### Changement de numéro (R-51) et email (R-54)

Endpoints `me/phone/change` (OTP sur le nouveau numéro, + ancien selon décision 5) et
`me/email/change` (OTP sur la nouvelle adresse) ; le champ n'est modifié qu'après
vérification. Le compte de paiement (SPEC-02) n'est **pas** modifié implicitement.

### Suppression de compte (R-52)

`DELETE /me/` (ou `POST /me/delete/`) : refus si commande vivante ; sinon révocation des
jetons, désactivation des `DeviceToken`, archivage des annonces, anonymisation (SPEC-06).
Page web publique décrivant la procédure (exigence Google Play).

### WebSocket (R-53)

Ticket court à usage unique (`POST /ws-ticket/` ⇒ jeton 30 s en Redis) passé en query-string
à la place du JWT ; middleware : vérifie `is_active`. Désactiver la journalisation de la
query-string sur `/ws/` dans nginx en attendant.

## Fichiers concernés

`users/views.py`, `users/serializers.py`, `users/services/otpservice.py`,
`users/services/smsservice.py` (+ nouveau fournisseur selon décision 1), `users/urls.py`,
`users/models.py`, `chat/middleware.py`, `back_sentaa/settings.py`, `nginx/*.conf`,
migrations, tests `users/`, `chat/`.

## Hors scope

Compte de paiement (SPEC-02), politique de conservation des données (SPEC-06).

## Critères d'acceptation

- [ ] Un compte ne devient actif qu'après preuve de possession du numéro.
- [ ] Varier `X-Forwarded-For` ne contourne plus aucun throttle.
- [ ] Au-delà du seuil d'essais, un code juste est refusé.
- [ ] Inscription sans email ⇒ 201 et OTP SMS envoyé.
- [ ] Un utilisateur peut changer de numéro et supprimer son compte.

## Tests exigés (doivent échouer avant le correctif)

- 6 essais faux puis le bon code ⇒ refus.
- Même numéro, `X-Forwarded-For` différents ⇒ limite par numéro atteinte.
- Inscription sans email ⇒ pas d'envoi vers `"None"` (prouve R-50 avant correctif).
- Compte non vérifié ⇒ ne peut pas obtenir de jetons.
- Suppression avec commande vivante ⇒ refus.
- Connexion WebSocket d'un utilisateur désactivé ⇒ fermée.

## Migration et risques

- Comptes existants : considérés vérifiés (ils se sont déjà connectés par OTP SMS) ou
  re-vérification au prochain login — à décider.
- Changer le seuil nginx en prod sans mesure préalable peut ouvrir la porte au bourrage
  d'OTP : déployer d'abord les limites par numéro.
