#!/usr/bin/env bash
# Vérifie un jeton d'accès au stockage des sauvegardes (SPEC-08), avant de le mettre en service.
# À lancer sur un poste avec Docker. Les clés sont saisies au clavier (rien n'est affiché, rien
# ne reste dans l'historique du shell ni dans la liste des processus).
#
# Usage :
#   scripts/check-backup-token.sh rw   # jeton du VPS : lire, écrire, relire, supprimer
#   scripts/check-backup-token.sh ro   # jeton du test de restauration : lecture seule
#
# Variables facultatives pour éviter la saisie : BACKUP_S3_BUCKET, BACKUP_S3_ENDPOINT,
# BACKUP_S3_ACCESS_KEY_ID, BACKUP_S3_SECRET_ACCESS_KEY, BACKUP_S3_PROVIDER, BACKUP_PREFIX.
set -euo pipefail

mode=${1:-}
if [[ "$mode" != rw && "$mode" != ro ]]; then
    sed -n '2,11p' "$0"
    exit 2
fi

repo_root=$(cd "$(dirname "$0")/.." && pwd)

ask() { # ask VAR "invite" [secret]
    local name=$1
    [[ -n "${!name:-}" ]] && return
    if [[ "${3:-}" == secret ]]; then
        read -r -s -p "$2 : " "$name"
        echo
    else
        read -r -p "$2 : " "$name"
    fi
}

ask BACKUP_S3_BUCKET "Nom du bucket"
ask BACKUP_S3_ENDPOINT "Endpoint S3 (https://<account-id>[.eu].r2.cloudflarestorage.com)"
ask BACKUP_S3_ACCESS_KEY_ID "Access Key ID" secret
ask BACKUP_S3_SECRET_ACCESS_KEY "Secret Access Key" secret
# Retire espaces et retours à la ligne collés avec la clé.
for var in BACKUP_S3_BUCKET BACKUP_S3_ENDPOINT BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY; do
    printf -v "$var" '%s' "$(tr -d '[:space:]' <<< "${!var}")"
done
# Une clé S3 de Cloudflare R2 fait 32 caractères (Access Key ID) et 64 (Secret Access Key).
# Une autre longueur indique souvent que la « Token value » (cfat_…) a été collée à la place.
echo "Access Key ID : ${#BACKUP_S3_ACCESS_KEY_ID} caractères (attendu : 32)"
echo "Secret        : ${#BACKUP_S3_SECRET_ACCESS_KEY} caractères (attendu : 64)"
if [[ ${#BACKUP_S3_ACCESS_KEY_ID} -ne 32 || ${#BACKUP_S3_SECRET_ACCESS_KEY} -ne 64 ]]; then
    echo "AVERTISSEMENT : longueurs inattendues, vérifiez les valeurs copiées." >&2
fi
export BACKUP_S3_BUCKET BACKUP_S3_ENDPOINT BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY
export BACKUP_S3_PROVIDER=${BACKUP_S3_PROVIDER:-Cloudflare}
export BACKUP_PREFIX=${BACKUP_PREFIX:-prod}
export MODE=$mode

docker build -q -t sentaa-pgbackup:token-check "$repo_root/deploy/backup" > /dev/null
# `-e NOM` sans valeur : Docker lit la variable dans l'environnement, la clé n'apparaît pas
# dans la ligne de commande.
docker run --rm \
    -e BACKUP_S3_BUCKET -e BACKUP_S3_ENDPOINT -e BACKUP_S3_ACCESS_KEY_ID \
    -e BACKUP_S3_SECRET_ACCESS_KEY -e BACKUP_S3_PROVIDER -e BACKUP_PREFIX -e MODE \
    -e RCLONE_LOG_LEVEL=ERROR \
    sentaa-pgbackup:token-check sh -c '
set -eu
. /usr/local/lib/pgbackup/common.sh
f="$REMOTE/_token-test/$(date -u +%Y%m%dT%H%M%SZ).txt"
echo "1/4 lecture du bucket"
rclone lsf "backup:$BACKUP_S3_BUCKET" --max-depth 1 > /dev/null
echo "    OK"
if [ "$MODE" = ro ]; then
    echo "2/4 l'"'"'écriture doit être REFUSÉE (jeton lecture seule)"
    if echo test | rclone rcat "$f" 2> /dev/null; then
        rclone deletefile "$f" || true
        echo "    ÉCHEC : ce jeton peut écrire, il devrait être en lecture seule" >&2
        exit 1
    fi
    echo "    OK (refusée)"
else
    echo "2/4 écriture"
    echo test | rclone rcat "$f"
    echo "    OK"
    echo "3/4 relecture"
    [ "$(rclone cat "$f")" = test ]
    echo "    OK"
    echo "4/4 suppression (utilisée par la rétention)"
    rclone deletefile "$f"
    echo "    OK"
fi
echo "Jeton valide."
'
