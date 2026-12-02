#!/usr/bin/env bash
# Test de restauration (SPEC-08, R-77), à lancer chaque mois sur une machine jetable : un
# poste ou un petit VPS avec Docker, JAMAIS le VPS de prod.
#
# Restaure la dernière sauvegarde (ou celle demandée) dans un Postgres éphémère, vérifie que
# les tables principales sont lisibles, contrôle l'âge de la sauvegarde (RPO 24 h) et
# chronomètre le tout (RTO visé : 1 h). Tout est supprimé à la fin.
#
# Usage :
#   scripts/restore-test.sh <fichier-env> <clé-privée-age> [latest|<horodatage>]
#
# <fichier-env> ne contient QUE l'accès au stockage (voir deploy/README.md) :
#   BACKUP_S3_BUCKET, BACKUP_S3_ENDPOINT, BACKUP_S3_ACCESS_KEY_ID,
#   BACKUP_S3_SECRET_ACCESS_KEY, BACKUP_PREFIX (prod), éventuellement BACKUP_S3_PROVIDER.
# Utiliser un jeton en lecture seule.
#
# Variables optionnelles : RESTORE_TEST_NETWORK (réseau Docker supplémentaire auquel relier
# le conteneur de restauration, ex. pour un stockage local de test), RESTORE_TEST_MAX_AGE_HOURS
# (défaut 26 : 24 h de RPO + marge).
set -euo pipefail

if [[ $# -lt 2 ]]; then
    sed -n '2,20p' "$0"
    exit 2
fi

env_file=$(realpath "$1")
identity=$(realpath "$2")
which=${3:-latest}
max_age_hours=${RESTORE_TEST_MAX_AGE_HOURS:-26}

[[ -r "$env_file" ]] || { echo "Fichier d'environnement illisible : $env_file" >&2; exit 2; }
[[ -r "$identity" ]] || { echo "Clé privée age illisible : $identity" >&2; exit 2; }

repo_root=$(cd "$(dirname "$0")/.." && pwd)
run_id="sentaa-restore-test-$$"
db="$run_id-db"
image="sentaa-pgbackup:restore-test"
db_password=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')

cleanup() {
    docker rm -f "$db" > /dev/null 2>&1 || true
    docker network rm "$run_id" > /dev/null 2>&1 || true
}
trap cleanup EXIT

step() { echo "==> $*"; }

start=$(date +%s)

step "Construction de l'image de restauration"
docker build -q -t "$image" "$repo_root/deploy/backup" > /dev/null

step "Démarrage d'un Postgres 16 vierge"
docker network create "$run_id" > /dev/null
docker run -d --name "$db" --network "$run_id" \
    -e POSTGRES_DB=sentaa -e POSTGRES_USER=sentaa -e POSTGRES_PASSWORD="$db_password" \
    postgres:16-alpine > /dev/null
for _ in $(seq 60); do
    docker exec "$db" pg_isready -U sentaa -d sentaa -h 127.0.0.1 > /dev/null 2>&1 && break
    sleep 1
done
docker exec "$db" pg_isready -U sentaa -d sentaa -h 127.0.0.1 > /dev/null

restore() {
    local kind=$1
    local cid
    cid=$(docker create --network "$run_id" --env-file "$env_file" \
        -e PGHOST="$db" -e PGUSER=sentaa -e PGPASSWORD="$db_password" -e PGDATABASE=sentaa \
        -v "$identity:/run/secrets/age-identity:ro" \
        "$image" restore.sh "$kind" "$which")
    if [[ -n "${RESTORE_TEST_NETWORK:-}" ]]; then
        docker network connect "$RESTORE_TEST_NETWORK" "$cid"
    fi
    local status=0
    docker start -a "$cid" || status=$?
    docker rm "$cid" > /dev/null
    return "$status"
}

step "Restauration de la base ($which)"
if ! output=$(restore postgres | tee /dev/stderr); then
    echo "ÉCHEC : la restauration de la base a échoué (voir ci-dessus)" >&2
    exit 1
fi
backup=$(sed -n 's/^RESTORED_BACKUP=//p' <<< "$output")

step "Vérification du contenu"
psql_q() { docker exec "$db" psql -U sentaa -d sentaa -v ON_ERROR_STOP=1 -tAc "$1"; }
migrations=$(psql_q "select count(*) from django_migrations")
if [[ "$migrations" -eq 0 ]]; then
    echo "ÉCHEC : la table django_migrations est vide" >&2
    exit 1
fi
echo "    migrations appliquées : $migrations (dernière : $(psql_q \
    "select app || '.' || name from django_migrations order by applied desc, id desc limit 1"))"
# Une table manquante ou illisible fait échouer le test (set -e ne voit pas une erreur
# dans une substitution utilisée par echo, d'où la variable intermédiaire).
for table in users_user escrow_order escrow_paymenttransaction deliveries; do
    rows=$(psql_q "select count(*) from $table")
    echo "    $table : $rows lignes"
done

step "Restauration des médias (contrôle du déchiffrement de l'archive)"
if restore media > /dev/null 2>&1; then
    echo "    archive médias lisible"
else
    echo "    AVERTISSEMENT : archive médias absente ou illisible" >&2
fi

end=$(date +%s)
duration=$((end - start))

# Horodatage de la forme 20261202T020000Z.
backup_epoch=$(date -u -d "$(sed -E 's/^(.{4})(.{2})(.{2})T(.{2})(.{2})(.{2})Z$/\1-\2-\3 \4:\5:\6/' \
    <<< "$backup")" +%s)
age_hours=$(((end - backup_epoch) / 3600))

echo
echo "Sauvegarde restaurée : $backup (âge : ${age_hours} h)"
echo "Durée totale         : $((duration / 60)) min $((duration % 60)) s (RTO visé : 60 min)"

if [[ "$which" == "latest" && "$age_hours" -gt "$max_age_hours" ]]; then
    echo "ÉCHEC : la dernière sauvegarde a plus de ${max_age_hours} h, elles ne tournent plus." >&2
    exit 1
fi
echo "Test de restauration réussi."
