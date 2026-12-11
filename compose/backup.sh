#!/usr/bin/env bash
# Backs up a running Baseveo Compose stack into one folder: the database (pg_dump, custom
# format) and the storage files, taken together so that they match.
#
#   compose/backup.sh [folder]     default: backups/<UTC date and time>
#
# The storage service is stopped while the backup runs, so that no file is added or removed
# between the database dump and the copy of the files; the other services keep running. The
# folder holds the users' data, including password hashes: keep it as private as compose/.env,
# which it does not contain. compose/restore.sh puts it back. Guide:
# https://docs.baseveo.com/self-hosting/backup/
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
target=${1:-backups/$(date -u +%Y%m%dT%H%M%SZ)}

if [ -e "$target" ] && [ -n "$(ls -A "$target")" ]; then
  echo "backup: $target is not empty" >&2
  exit 1
fi
if [ -z "$("${compose[@]}" ps --quiet --status running postgres)" ]; then
  echo "backup: postgres is not running" >&2
  exit 1
fi
# The tar of the stack's Postgres image copies the files: no other image to download.
image=$("${compose[@]}" config --images postgres)

umask 077
mkdir -p "$target"

if [ -n "$("${compose[@]}" ps --quiet --status running storage)" ]; then
  "${compose[@]}" stop storage
  trap '"${compose[@]}" start storage' EXIT
fi

echo "backup: database"
"${compose[@]}" exec -T postgres pg_dump --username baseveo --dbname baseveo --format custom >"$target/database.dump"

echo "backup: storage files"
docker run --rm --volume "${project}_storage-data:/data:ro" "$image" \
  tar --create --file - --directory /data --exclude './.upload-*' . >"$target/storage.tar"

(cd "$target" && sha256sum database.dump storage.tar >SHA256SUMS)
echo "backup: done in $target"
