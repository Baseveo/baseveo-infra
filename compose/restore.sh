#!/usr/bin/env bash
# Restores a folder written by compose/backup.sh into a stopped Baseveo Compose stack whose
# volumes do not exist yet, for example on a new server, or after `docker compose down -v`.
#
#   compose/restore.sh <folder>
#
# compose/.env must be the one of the backed-up stack, or at least keep its JWT and
# MFA_ENCRYPTION_KEY values (see the guide). Postgres creates its users from compose/.env, then
# the dump brings back every schema, row and privilege. The script never deletes a volume: it
# stops if one exists. Guide: https://baseveo.com/docs/self-hosting/backup/
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
# COMPOSE_FILE, when set, names the Compose files of the stack, for example with the
# production overlay or a file of your own; otherwise the base file.
if [ -n "${COMPOSE_FILE:-}" ]; then
  compose=(docker compose)
else
  compose=(docker compose --file "$here/docker-compose.yml")
fi
project=${COMPOSE_PROJECT_NAME:-baseveo}
source=${1:?usage: compose/restore.sh <backup folder>}

(cd "$source" && sha256sum --check --quiet SHA256SUMS)

if [ -n "$("${compose[@]}" ps --quiet)" ]; then
  echo "restore: stop the stack first: docker compose ... down" >&2
  exit 1
fi
for volume in postgres-data storage-data; do
  if docker volume inspect "${project}_$volume" >/dev/null 2>&1; then
    echo "restore: the volume ${project}_$volume already exists; remove it (docker volume rm) once you are sure nothing in it is needed" >&2
    exit 1
  fi
done
image=$("${compose[@]}" config --images postgres)

echo "restore: database"
# A new volume: the image runs initdb/10-baseveo-users.sh, which creates the roles and users.
"${compose[@]}" up --detach --wait postgres
# --clean drops what the init script created (the empty auth schema) before the dump recreates
# it; one transaction, so a failure leaves an empty database rather than half of one.
"${compose[@]}" exec -T postgres pg_restore --username baseveo --dbname baseveo \
  --clean --if-exists --single-transaction --exit-on-error <"$source/database.dump"

echo "restore: storage files"
# Creates the storage volume without starting the service.
"${compose[@]}" create storage
docker run --rm --interactive --volume "${project}_storage-data:/data" "$image" \
  tar --extract --file - --directory /data --same-owner <"$source/storage.tar"

"${compose[@]}" stop postgres
echo "restore: done; start the stack as usual (docker compose ... up -d)"
