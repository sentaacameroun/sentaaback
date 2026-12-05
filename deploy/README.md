# Déploiement Sentaa — VPS unique, staging + prod isolés

Architecture volontairement simple, 3 briques indépendantes (aucun registry, aucun réseau
Docker partagé entre stacks) :

```
                      ┌──────────────────────────────────────────┐
   Internet 443 ─────▶│  Gateway nginx (docker-compose.gateway)  │  TLS (Let's Encrypt)
                      │  network_mode: host                       │
                      └──────┬───────────────┬───────────────┬───┘
                 api.sentaa.net      dev.sentaa.net      sentaa.net (+ www)
                      │ 127.0.0.1:8001   │ 127.0.0.1:8002      │ fichiers statiques
          ┌───────────▼──────────┐ ┌─────▼────────────────┐ ┌──▼─────────────────┐
          │  Stack PROD          │ │  Stack STAGING        │ │  Site vitrine       │
          │  docker-compose.prod │ │  docker-compose.stag. │ │  /var/www/sentaa.net│
          │  nginx→web→celery…db │ │  nginx→web→celery…db  │ │  (html/css/js)      │
          │  projet: sentaa-prod │ │  projet:sentaa-staging│ │  servi directement  │
          └───────────────────────┘ └────────────────────────┘ └─────────────────────┘
```

1. **Gateway** (`docker-compose.gateway.yml`) — seul service sur `80/443`, termine le TLS,
   route chaque domaine vers le nginx interne du stack via la loopback. Tourne en
   `network_mode: host`. Config : `nginx/nginx.conf`. Sert aussi directement le **site
   vitrine statique** `sentaa.net` (html/css/js, dépôt séparé — pas de proxy vers un stack).
2. **Stacks applicatifs** (`docker-compose.prod.yml` / `docker-compose.staging.yml`) — chacun
   complet et isolé (projet/volumes/réseaux séparés) : `db` + `redis` + `web` (Django ASGI) +
   `celery_worker` + `celery_beat` + `flower` + `nginx` interne. Le nginx interne sert
   `/static/` + `/media/` et proxifie le reste (WebSockets `/ws/` inclus). Configs :
   `nginx/nginx.prod.conf`, `nginx/nginx.staging.conf`.
3. **TLS** (`scripts/setup-ssl.sh` / `scripts/renew-ssl.sh`) — certbot sur l'hôte, 1 certificat
   SAN pour les deux domaines, renouvellement par cron.

Le CI/CD (`.github/workflows/deploy.yml`) build **sur le VPS** : `git reset --hard` puis
`docker compose build && up -d`. `dev` → staging, `main` → prod.

---

## Mise en place initiale du VPS (une seule fois)

Prérequis : Docker + Docker Compose v2, utilisateur non-root dans le groupe `docker`,
DNS `api.sentaa.net`, `dev.sentaa.net`, `sentaa.net` **et** `www.sentaa.net` pointant vers
l'IP du VPS.

### 1. Cloner le repo dans les deux dossiers

```bash
sudo mkdir -p /var/www/sentaa-backend /var/www/sentaa-backend-dev
sudo chown "$USER" /var/www/sentaa-backend /var/www/sentaa-backend-dev

git clone <url-repo> /var/www/sentaa-backend        # prod
git -C /var/www/sentaa-backend checkout main

git clone <url-repo> /var/www/sentaa-backend-dev    # staging
git -C /var/www/sentaa-backend-dev checkout dev
```

> Le VPS doit pouvoir `git fetch` sans interaction (clé de déploiement / HTTPS avec token).

### 2. Fichier `.env` par environnement

```bash
cp /var/www/sentaa-backend/.env.example     /var/www/sentaa-backend/.env
cp /var/www/sentaa-backend-dev/.env.example /var/www/sentaa-backend-dev/.env
```

Éditer chaque `.env` : au minimum `SECRET_KEY`, `POSTGRES_PASSWORD`, `FLOWER_PASSWORD`, et les
clés externes voulues (`NOTCHPAY_*`, `TWILIO_*`, `CLOUDINARY_*`). `ALLOWED_HOSTS` est fixé par
le compose (pas besoin de le mettre). Ces `.env` ne sont **jamais** commités.

En prod, renseigner aussi `SENTRY_DSN` et les variables `BACKUP_*` (voir « Sauvegardes » et
« Monitoring » plus bas) **avant** le premier démarrage : sans elles, le conteneur `pgbackup`
refuse de démarrer et redémarre en boucle. En staging, seul `SENTRY_DSN` est utile.

### 3. TLS + gateway (une seule fois)

```bash
cd /var/www/sentaa-backend
CERTBOT_EMAIL=contact@sentaa.net ./scripts/setup-ssl.sh
```

Émet le certificat SAN (api + dev), démarre la gateway, installe le cron de renouvellement.

### 4. Site vitrine statique (sentaa.net)

Dépôt séparé du backend (html/css/js « en dur », pas de build). À cloner **sur le VPS
uniquement** (aucun CI/CD dans ce repo pour ce site — mise à jour manuelle via `git pull`) :

```bash
sudo mkdir -p /var/www/sentaa.net
sudo git clone <url-du-repo-site> /var/www/sentaa.net
```

`index.html` doit être à la racine de ce dossier (c'est la racine servie par nginx). DNS
`sentaa.net` **et** `www.sentaa.net` → IP du VPS, puis, une fois la gateway démarrée (étape 3) :

```bash
cd /var/www/sentaa-backend   # n'importe quel checkout du repo backend suffit
CERTBOT_EMAIL=contact@sentaa.net ./scripts/setup-ssl-site.sh
```

Émet un certificat séparé de celui d'api/dev (`sentaa.net` + `www.sentaa.net`), recharge la
gateway. `www.sentaa.net` redirige en 301 vers `sentaa.net`. Mise à jour ensuite :
`cd /var/www/sentaa.net && sudo git pull` — nginx sert les fichiers directement, pas de restart.

### 5. Premier démarrage des stacks

```bash
cd /var/www/sentaa-backend     && docker compose -f docker-compose.prod.yml    up -d --build
cd /var/www/sentaa-backend-dev && docker compose -f docker-compose.staging.yml up -d --build
```

`web` joue automatiquement `migrate` + `collectstatic` (via `entrypoint.sh`, `RUN_MIGRATIONS=true`).

### 6. Secrets GitHub (Settings → Environments : `staging` et `prod`)

| Secret         | Description                                  |
|----------------|----------------------------------------------|
| `VPS_HOST`     | IP / hostname du VPS                         |
| `VPS_USER`     | utilisateur SSH (groupe `docker`)            |
| `VPS_SSH_KEY`  | clé privée SSH autorisée sur le VPS          |
| `VPS_PORT`     | port SSH (souvent `22`)                      |

Ensuite, tout push sur `dev`/`main` déclenche tests → build sur le VPS → `up -d`.

---

## Opérations courantes

```bash
# Logs
docker compose -f docker-compose.prod.yml logs -f web

# Superuser (ou via DJANGO_SUPERUSER_* dans .env au premier démarrage)
docker compose -f docker-compose.prod.yml exec web python manage.py createsuperuser

# Monitoring Celery (Flower) — tunnel SSH (prod 5555, staging 5556)
ssh -L 5555:localhost:5555 <user>@<vps>   # puis http://localhost:5555

# Renouvellement TLS manuel (sinon cron)
./scripts/renew-ssl.sh
```

## Sauvegardes (prod)

Le conteneur `pgbackup` (`deploy/backup/`) fait chaque nuit un `pg_dump` de la base et une
archive du volume `media`, les chiffre avec [age](https://age-encryption.org) et les envoie
sur Cloudflare R2. Objectifs retenus : perte de données maximale (RPO) **24 h**, remise en
ligne (RTO) **1 h**. Fréquence et rétention se règlent dans `.env` (`BACKUP_SCHEDULE`, cron
en UTC, et `BACKUP_RETENTION_DAYS`).

Le VPS ne détient que la clé **publique** age : un attaquant qui prend le serveur ne peut
pas lire les sauvegardes déjà envoyées. La clé **privée** reste hors du VPS (gestionnaire de
mots de passe + une copie hors ligne). La perdre rend toutes les sauvegardes illisibles.

Organisation dans le bucket : `<bucket>/prod/postgres/<horodatage>.dump.age` et
`<bucket>/prod/media/<horodatage>.tar.gz.age` (horodatage UTC, ex. `20261202T020000Z`).

### Mise en place (une seule fois)

1. **Clés age**, sur ton poste (pas sur le VPS) :
   ```bash
   docker run --rm postgres:16-alpine sh -c 'apk add -q age && age-keygen' > sentaa-backup-identity.txt
   grep 'public key' sentaa-backup-identity.txt   # age1… → BACKUP_AGE_RECIPIENT
   ```
   Ranger `sentaa-backup-identity.txt` dans le gestionnaire de mots de passe, puis le
   supprimer du disque.
2. **Bucket R2** : Cloudflare → R2 → créer le bucket `sentaa-backups`. L'activation de R2
   peut demander d'enregistrer un moyen de paiement, même dans l'offre gratuite (10 Go).
3. **Deux jetons API R2** limités à ce bucket :
   - *Object Read & Write* pour le VPS → `BACKUP_S3_ACCESS_KEY_ID` / `BACKUP_S3_SECRET_ACCESS_KEY` ;
   - *Object Read only* pour les tests de restauration.
   `BACKUP_S3_ENDPOINT` = `https://<account-id>.r2.cloudflarestorage.com`.
4. **Heartbeat Better Stack** (voir « Monitoring ») → `BACKUP_HEARTBEAT_URL`.
5. Renseigner ces variables dans `/var/www/sentaa-backend/.env`, puis :
   ```bash
   docker compose -f docker-compose.prod.yml up -d --build pgbackup
   docker compose -f docker-compose.prod.yml exec pgbackup backup.sh        # première sauvegarde
   docker compose -f docker-compose.prod.yml exec pgbackup restore.sh list  # vérifier le bucket
   ```

Pour changer de fournisseur (Backblaze B2, AWS S3…), il suffit de modifier
`BACKUP_S3_PROVIDER` (nom de fournisseur rclone : `Cloudflare`, `AWS`, `Other`…),
`BACKUP_S3_ENDPOINT`, `BACKUP_S3_REGION` et les clés.

### Test de restauration mensuel (obligatoire)

Une sauvegarde jamais restaurée n'est pas une sauvegarde. Une fois par mois, sur une
machine jetable avec Docker (ton poste ou un petit VPS, **jamais** le VPS de prod) :

```bash
cat > restore-test.env <<'ENV'
BACKUP_S3_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
BACKUP_S3_BUCKET=sentaa-backups
BACKUP_S3_ACCESS_KEY_ID=<jeton lecture seule>
BACKUP_S3_SECRET_ACCESS_KEY=<jeton lecture seule>
BACKUP_PREFIX=prod
ENV
scripts/restore-test.sh restore-test.env sentaa-backup-identity.txt   # ou un horodatage précis
```

Le script restaure la dernière sauvegarde dans un Postgres vierge, vérifie les tables
principales et l'archive médias, échoue si la sauvegarde a plus de 26 h, affiche la durée
totale, puis supprime tout. Noter la date et la durée dans `REFACTOR_PLAN.md` (ou le
journal d'exploitation), puis effacer la clé privée et le fichier d'environnement.

### Reprise après sinistre (perte du VPS) — objectif 1 h

1. Nouveau VPS : suivre « Mise en place initiale » (étapes 1 à 3), avec le `.env` de prod
   (gestionnaire de mots de passe). **Ne pas** lancer tout le stack.
2. Démarrer la base seule, vide :
   ```bash
   cd /var/www/sentaa-backend
   docker compose -f docker-compose.prod.yml up -d db
   ```
3. Copier temporairement la clé privée sur le VPS (`~/age-identity.txt`, `chmod 600`), puis
   restaurer la base et les médias :
   ```bash
   docker compose -f docker-compose.prod.yml run --rm \
     -v ~/age-identity.txt:/run/secrets/age-identity:ro \
     pgbackup restore.sh postgres latest
   docker compose -f docker-compose.prod.yml run --rm \
     -v ~/age-identity.txt:/run/secrets/age-identity:ro \
     -v sentaa-prod_media_volume:/restore/media \
     pgbackup restore.sh media latest
   shred -u ~/age-identity.txt
   ```
4. `docker compose -f docker-compose.prod.yml up -d --build`, pointer le DNS sur la nouvelle
   IP si elle a changé, vérifier `https://api.sentaa.net/healthz`.
5. Les paiements reçus entre la sauvegarde et la panne ne sont pas dans la base : les
   rapprocher avec l'historique des fournisseurs de paiement (KPay, NotchPay).

`restore.sh` refuse d'écraser une base qui contient déjà le schéma Django. Pour restaurer
sur la prod existante (corruption, erreur humaine), arrêter d'abord `web`, `celery_worker`
et `celery_beat`, puis relancer la commande avec `-e RESTORE_FORCE=1`.

## Monitoring

- **Sentry** (erreurs) : projet `sentaa-backend` de l'organisation `sentaa`
  (https://sentaa.sentry.io, données hébergées dans l'UE). `SENTRY_DSN` dans le `.env` de prod
  et de staging (un seul projet : l'environnement est fixé par le compose, la release —
  `sentaa-backend@<commit>` — par le workflow de déploiement). DSN :
  `sentry dsn list sentaa/sentaa-backend` ou Settings → Projects → Client Keys. Exceptions des vues, des tâches Celery et tout
  log `ERROR` (dont les tâches escrow : reversements, réconciliations) remontent. Aucune
  donnée personnelle : pas d'utilisateur, de cookie ni de corps de requête, numéros de
  téléphone masqués (`back_sentaa/observability.py`).
  Règles d'alerte à créer dans Sentry (Alerts → Create alert → Issues), envoi par email :
  1. « Nouvelle erreur en prod » : *A new issue is created*, filtre `environment:production`.
  2. « Erreur argent » : *The issue is seen more than 0 times in 1 minute*, filtres
     `environment:production` et *The event's logger attribute starts with* `escrow`
     (puis `logistics`), action toutes les 5 min au plus.
- **Better Stack** (uptime, alertes email) :
  1. Moniteur HTTP `https://api.sentaa.net/healthz`, attend un code 2xx, intervalle minimal
     de l'offre gratuite. `/healthz` renvoie 503 si la base, Redis ou Celery (worker ou
     beat arrêté depuis plus de 5 min, `HEALTHZ_CELERY_MAX_AGE_SECONDS`) est en panne.
  2. Moniteur heartbeat « Sauvegarde prod » : période 1 jour, tolérance 2 h →
     `BACKUP_HEARTBEAT_URL`. Alerte si aucune sauvegarde réussie dans la période, ou
     immédiatement en cas d'échec signalé.
  3. Facultatif : même moniteur HTTP sur `https://dev.sentaa.net/healthz`.
- **Sondes** : `/healthz/live` (base + Redis) sert au healthcheck Docker de `web` ; elle
  n'inclut pas Celery, sinon un worker arrêté empêcherait `web` d'être sain et donc les
  workers de redémarrer (`depends_on`). Réponse : `{"status": "ok"|"error", "checks": {…}}`.

## Notes

- **Ports internes** `127.0.0.1:8001` (prod) / `127.0.0.1:8002` (staging) : loopback uniquement,
  invisibles d'internet ; seule la gateway (sur le réseau hôte) les atteint.
- **Réseau `backend` `internal: true`** : `db`/`redis` n'ont aucun accès internet.
- **Média** : servis par le nginx interne depuis le volume `media_volume`. Si Cloudinary/S3 est
  configuré, les fichiers passent par ces services et `/media/` local reste inutilisé (inoffensif).
- **CSRF admin** : si tu utilises l'admin Django derrière HTTPS, pense à ajouter
  `CSRF_TRUSTED_ORIGINS=https://api.sentaa.net,https://dev.sentaa.net` (settings) — non bloquant
  pour l'API JWT.
