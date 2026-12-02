# Conteneur de sauvegarde Postgres (SPEC-08, R-77). Même version majeure que le service `db`
# (pg_dump doit être au moins aussi récent que le serveur).
FROM postgres:16-alpine

RUN apk add --no-cache rclone age curl

COPY common.sh /usr/local/lib/pgbackup/common.sh
COPY entrypoint.sh backup.sh restore.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/backup.sh /usr/local/bin/restore.sh

ENTRYPOINT ["entrypoint.sh"]
CMD ["cron"]
