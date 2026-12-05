#!/bin/sh
# Sauvegarde chiffrée de Postgres (et des médias) vers le stockage objet (SPEC-08, R-77).
#
# Chiffrement côté client avec age : le conteneur ne connaît que la clé PUBLIQUE
# (BACKUP_AGE_RECIPIENT). La clé privée reste hors du VPS ; une compromission du serveur ne
# permet donc pas de lire les sauvegardes déjà envoyées.
#
# Lancement manuel : docker compose -f docker-compose.prod.yml exec pgbackup backup.sh
set -eu
set -o pipefail

. /usr/local/lib/pgbackup/common.sh

: "${BACKUP_AGE_RECIPIENT:?BACKUP_AGE_RECIPIENT manquant (clé publique age)}"
: "${BACKUP_RETENTION_DAYS:=30}"
: "${BACKUP_MEDIA:=true}"
MEDIA_DIR="${BACKUP_MEDIA_DIR:-/backup-sources/media}"

# Heartbeat Better Stack : un ping à chaque succès, `/fail` en cas d'échec. Sans ping dans
# la période attendue, Better Stack alerte (sauvegardes arrêtées ou conteneur absent).
heartbeat() {
    [ -n "${BACKUP_HEARTBEAT_URL:-}" ] || return 0
    curl -fsS -m 10 --retry 3 -o /dev/null "${BACKUP_HEARTBEAT_URL}$1" \
        || log "heartbeat injoignable (${1:-succès})"
}

WORKDIR=$(mktemp -d)
on_exit() {
    status=$?
    rm -rf "$WORKDIR"
    if [ "$status" -ne 0 ]; then
        log "ÉCHEC de la sauvegarde (code $status)"
        heartbeat /fail
    fi
}
trap on_exit EXIT

stamp=$(date -u +%Y%m%dT%H%M%SZ)
log "début de la sauvegarde $stamp"

dump="$WORKDIR/$stamp.dump.age"
pg_dump --format=custom --no-owner --no-privileges \
    | age --encrypt --recipient "$BACKUP_AGE_RECIPIENT" > "$dump"
rclone copyto "$dump" "$REMOTE/postgres/$stamp.dump.age"
log "postgres : $(du -h "$dump" | cut -f1) envoyés"

if [ "$BACKUP_MEDIA" = "true" ] && [ -d "$MEDIA_DIR" ]; then
    archive="$WORKDIR/$stamp.tar.gz.age"
    tar -C "$MEDIA_DIR" -czf - . \
        | age --encrypt --recipient "$BACKUP_AGE_RECIPIENT" > "$archive"
    rclone copyto "$archive" "$REMOTE/media/$stamp.tar.gz.age"
    log "médias : $(du -h "$archive" | cut -f1) envoyés"
fi

# Rétention : seulement après un envoi réussi, il reste donc toujours au moins la sauvegarde
# du jour, même après une longue série d'échecs.
rclone delete --min-age "${BACKUP_RETENTION_DAYS}d" "$REMOTE/"

heartbeat ""
log "sauvegarde $stamp terminée"
