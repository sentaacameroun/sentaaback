#!/bin/sh
# Restauration d'une sauvegarde (SPEC-08, R-77). Même code pour le test mensuel
# (scripts/restore-test.sh) et pour une vraie reprise après sinistre (deploy/README.md).
#
# Usage :
#   restore.sh list
#   restore.sh postgres [latest|<horodatage>]   vers PGHOST/PGDATABASE
#   restore.sh media    [latest|<horodatage>]   vers RESTORE_MEDIA_DIR (défaut /restore/media)
#
# La clé privée age est montée en lecture seule (BACKUP_AGE_IDENTITY_FILE, défaut
# /run/secrets/age-identity). Elle n'est jamais stockée sur le VPS de prod.
set -eu
set -o pipefail

. /usr/local/lib/pgbackup/common.sh

usage() {
    die "usage : restore.sh list | restore.sh postgres|media [latest|<horodatage>]"
}

latest() {
    rclone lsf --files-only "$REMOTE/$1/" | grep -- "$2\$" | sort | tail -n 1
}

kind="${1:-}"
which="${2:-latest}"

case "$kind" in
    list)
        rclone lsl "$REMOTE/"
        exit 0
        ;;
    postgres) suffix=".dump.age" ;;
    media) suffix=".tar.gz.age" ;;
    *) usage ;;
esac

identity="${BACKUP_AGE_IDENTITY_FILE:-/run/secrets/age-identity}"
[ -r "$identity" ] || die "clé privée age introuvable : $identity"

if [ "$which" = "latest" ]; then
    name=$(latest "$kind" "$suffix")
    [ -n "$name" ] || die "aucune sauvegarde $kind dans $REMOTE/$kind/"
else
    name="$which$suffix"
fi
log "restauration de $kind/$name"
# Ligne lue par scripts/restore-test.sh pour contrôler l'âge de la sauvegarde.
echo "RESTORED_BACKUP=${name%"$suffix"}"

WORKDIR=$(mktemp -d)
trap 'rm -rf "$WORKDIR"' EXIT

if [ "$kind" = "postgres" ]; then
    # Garde-fou : ne jamais écraser une base qui contient déjà le schéma Django.
    has_schema=$(psql -tAc "select to_regclass('public.django_migrations') is not null")
    if [ "$has_schema" = "t" ] && [ "${RESTORE_FORCE:-0}" != "1" ]; then
        die "la base $PGDATABASE n'est pas vide ; RESTORE_FORCE=1 pour l'écraser"
    fi
    rclone cat "$REMOTE/postgres/$name" \
        | age --decrypt --identity "$identity" > "$WORKDIR/restore.dump"
    pg_restore --exit-on-error --single-transaction --no-owner --no-privileges \
        --clean --if-exists --dbname "$PGDATABASE" "$WORKDIR/restore.dump"
else
    target="${RESTORE_MEDIA_DIR:-/restore/media}"
    mkdir -p "$target"
    rclone cat "$REMOTE/media/$name" \
        | age --decrypt --identity "$identity" \
        | tar -C "$target" -xzf -
    log "médias : $(find "$target" -type f | wc -l) fichiers restaurés dans $target"
fi

log "restauration de $kind/$name terminée"
