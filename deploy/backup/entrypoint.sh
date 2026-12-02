#!/bin/sh
# `cron` (défaut) : planifie backup.sh selon BACKUP_SCHEDULE. Toute autre commande est
# exécutée telle quelle (ex. `restore.sh postgres latest`).
set -eu

if [ "${1:-cron}" != "cron" ]; then
    exec "$@"
fi

. /usr/local/lib/pgbackup/common.sh
: "${BACKUP_AGE_RECIPIENT:?BACKUP_AGE_RECIPIENT manquant (clé publique age)}"
: "${PGPASSWORD:?PGPASSWORD manquant}"

# 02:00 UTC = 03:00 à Douala, heure creuse.
schedule="${BACKUP_SCHEDULE:-0 2 * * *}"
[ "$(echo "$schedule" | wc -w)" -eq 5 ] || die "BACKUP_SCHEDULE doit avoir 5 champs cron : '$schedule'"

# crond ne transmet pas l'environnement du conteneur aux tâches : on le fige dans un fichier
# lisible par root seul, chargé avant chaque sauvegarde.
umask 077
export -p > /etc/pgbackup.env
echo "$schedule . /etc/pgbackup.env && /usr/local/bin/backup.sh > /proc/1/fd/1 2>&1" \
    > /etc/crontabs/root

log "planification : '$schedule' (UTC), destination $REMOTE, rétention ${BACKUP_RETENTION_DAYS:-30} jours"
exec crond -f -l 8
