# Configuration partagée par backup.sh et restore.sh (sourcée, pas exécutée).
#
# Le stockage est un remote rclone nommé `backup`, configuré par les variables BACKUP_S3_*
# (Cloudflare R2 par défaut, tout fournisseur compatible S3 convient). Pour un test local,
# RCLONE_CONFIG_BACKUP_TYPE=local et BACKUP_S3_BUCKET=<dossier> évitent tout stockage distant.

log() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [pgbackup] $*"
}

die() {
    log "ERREUR : $*" >&2
    exit 1
}

: "${BACKUP_PREFIX:=prod}"
: "${BACKUP_S3_BUCKET:?BACKUP_S3_BUCKET manquant}"

export RCLONE_CONFIG_BACKUP_TYPE="${RCLONE_CONFIG_BACKUP_TYPE:-s3}"
if [ "$RCLONE_CONFIG_BACKUP_TYPE" = "s3" ]; then
    export RCLONE_CONFIG_BACKUP_PROVIDER="${BACKUP_S3_PROVIDER:-Cloudflare}"
    export RCLONE_CONFIG_BACKUP_ENDPOINT="${BACKUP_S3_ENDPOINT:?BACKUP_S3_ENDPOINT manquant}"
    export RCLONE_CONFIG_BACKUP_ACCESS_KEY_ID="${BACKUP_S3_ACCESS_KEY_ID:?BACKUP_S3_ACCESS_KEY_ID manquant}"
    export RCLONE_CONFIG_BACKUP_SECRET_ACCESS_KEY="${BACKUP_S3_SECRET_ACCESS_KEY:?BACKUP_S3_SECRET_ACCESS_KEY manquant}"
    export RCLONE_CONFIG_BACKUP_REGION="${BACKUP_S3_REGION:-auto}"
    # Un jeton limité à un seul bucket ne peut pas le créer ni le lister au niveau du compte.
    export RCLONE_CONFIG_BACKUP_NO_CHECK_BUCKET=true
fi

REMOTE="backup:${BACKUP_S3_BUCKET}/${BACKUP_PREFIX}"
