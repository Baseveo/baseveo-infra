#!/usr/bin/env bash
# Run only against a local test engine. An optional prebuilt Postgres image avoids a build.
set -euo pipefail
cd "$(dirname "$0")"
fixture=$(mktemp -d)
identifier=$(cat /proc/sys/kernel/random/uuid)
primary="restore-$identifier"
secondary="control-$identifier"
cp docker-compose{,.restore-test}.yml *.sh "$fixture/"
cp -R postgres "$fixture/"
cat .env.example ci.env > "$fixture/.env"
cd "$fixture"
unset COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_PROFILES COMPOSE_PATH_SEPARATOR COMPOSE_DISABLE_ENV_FILE
echo "COMPOSE_PROJECT_NAME=$primary" >> .env
export COMPOSE_FILE=docker-compose.yml:docker-compose.restore-test.yml:local.yml
cat > local.yml <<'YAML'
volumes:
  postgres-data:
    name: db-${COMPOSE_PROJECT_NAME}
  storage-data:
    name: files-${COMPOSE_PROJECT_NAME}
YAML
if [[ -n ${1:-} ]]; then
  printf 'services:\n  postgres:\n    build: !reset null\n    image: %s\n    pull_policy: never\n' "$1" >> local.yml
fi
cleanup() {
  local failed=0
  export COMPOSE_FILE=docker-compose.yml:docker-compose.restore-test.yml:local.yml
  for name in "$primary" "$secondary"; do
    docker compose -p "$name" down --volumes || failed=1
  done
  rm -rf "$fixture" || failed=1
  if (( failed )); then exit 1; fi
}
# Check both names before allowing even the cleanup trap to remove volumes.
for name in "$primary" "$secondary"; do
  docker compose -p "$name" config --format json | jq -e --arg name "$name" '
    .name == $name and .volumes["postgres-data"].name == ("db-" + $name)
    and .volumes["storage-data"].name == ("files-" + $name)' >/dev/null
done
docker compose config --format json | jq -e --arg name "$primary" '.name == $name' >/dev/null
trap cleanup EXIT
sql() {
  docker compose exec -T postgres psql -X -At -v ON_ERROR_STOP=1 -U baseveo -d baseveo "$@"
}
seed() {
  docker compose up --detach --build --wait postgres
  image=$(docker compose config --images postgres)
  sql -c "CREATE TABLE marker (value text); INSERT INTO marker VALUES ('$1')"
  docker compose create storage
  docker run --rm -v "files-$1:/data" "$image" sh -ec '
    mkdir -p /data/nested
    printf "%s" "$1" > /data/file
    printf second > /data/nested/file
  ' sh "$1"
}
hashes() {
  docker run --rm -v "files-$1:/data:ro" "$image" sha256sum /data/file /data/nested/file
}
verify() {
  test "$(sql -c 'SELECT value FROM marker')" = "$1"
  hashes "$1" > actual
  diff -u "$1.expected" actual
}
# baseveo_platform owns the helpers and both guard event triggers fire for every session.
protected() {
  test "$(sql -c "SELECT coalesce((SELECT nspowner = 'baseveo_platform'::regrole FROM pg_namespace WHERE nspname = 'baseveo'), true)
    AND (SELECT count(*) FROM pg_event_trigger WHERE evtname LIKE 'baseveo\_guard\_%' AND evtenabled = 'A') = 2")" = t
}
reject() {
  if "$@" >log 2>&1 || ! grep -Fq "$expected" log; then
    echo "Expected refusal: $expected" >&2
    exit 1
  fi
}
(
  export COMPOSE_PROJECT_NAME=$secondary
  seed "$secondary"
  hashes "$secondary" > "$secondary.expected"
)
seed "$primary"
sql <<'SQL'
CREATE EXTENSION vector;
CREATE EXTENSION pg_cron;
CREATE TABLE items (id integer primary key, v vector(3));
INSERT INTO items VALUES (1,'[2,0,0]'), (2,'[0,0,0]'), (3,'[1,0,0]');
SELECT cron.schedule('restore-proof','0 0 1 1 *','SELECT 42');
SQL
# A server set up before baseveo_platform: no guard, and baseveo_api owns the helpers. Its
# backup must still restore into a protected server.
sql <<'SQL'
DROP EVENT TRIGGER baseveo_guard_ddl;
DROP EVENT TRIGGER baseveo_guard_drop;
DROP SCHEMA baseveo_guard CASCADE;
CREATE SCHEMA baseveo AUTHORIZATION baseveo_api;
CREATE FUNCTION baseveo.user_id() RETURNS uuid LANGUAGE sql STABLE AS $$ SELECT NULL::uuid $$;
ALTER FUNCTION baseveo.user_id() OWNER TO baseveo_api;
SQL
hashes "$primary" > "$primary.expected"
docker compose start storage
storage=$(docker compose ps --quiet --status running storage)
[[ -n $storage ]]
# A stale overlay must fail even when the other volume really exists.
echo "volumes: {storage-data: {name: files-$secondary}}" > stale.yml
COMPOSE_FILE=$COMPOSE_FILE:stale.yml expected="storage container mounting files-$secondary" reject ./backup.sh stale
echo "volumes: {postgres-data: {name: db-$secondary}}" > stale.yml
COMPOSE_FILE=$COMPOSE_FILE:stale.yml expected="postgres container mounting db-$secondary" reject ./backup.sh stale
running=$(docker compose ps --quiet --status running storage)
[[ $running == "$storage" ]]
# A running process without a usable API must never be reported as ready.
expected="Storage is not ready" reject ./backup.sh unready
[[ ! -e unready/SHA256SUMS ]]
running=$(docker compose ps --quiet --status running storage)
[[ $running == "$storage" ]]
docker compose stop storage
./backup.sh archive
running=$(docker compose ps --quiet --status running storage)
[[ -z $running ]]
docker compose down
expected="db-$primary already exists" reject ./restore.sh archive
docker volume rm "db-$primary"
expected="files-$primary already exists" reject ./restore.sh archive
docker volume rm "files-$primary"
docker compose up --detach --wait postgres
expected="files-$primary is missing" reject ./backup.sh missing
volumes=$(docker volume ls -q)
[[ $'\n'$volumes$'\n' != *$'\n'"files-$primary"$'\n'* ]]
docker compose down --volumes
./restore.sh --check archive > plan
printf 'Project: %s\nPostgres: db-%s\nStorage: files-%s\n' "$primary" "$primary" "$primary" > expected-plan
diff -u expected-plan plan
./restore.sh archive
docker compose up --detach --wait postgres
test "$(sql -c "SELECT count(*) FROM pg_extension WHERE extname IN ('vector','pg_cron')")" = 2
test "$(sql -c "SELECT string_agg(id::text, ',' ORDER BY v <-> '[0,0,0]'::vector) FROM items")" = 2,3,1
test "$(sql -c "SELECT count(*) FROM cron.job WHERE jobname='restore-proof' AND schedule='0 0 1 1 *' AND command='SELECT 42'")" = 1
verify "$primary"
protected
export COMPOSE_PROJECT_NAME=$secondary
image=$(docker compose config --images postgres)
verify "$secondary"


# Only an explicitly disabled profile may use the database-only format.
unset COMPOSE_PROJECT_NAME
docker compose down --volumes
cat > profile.yml <<'YAML'
services:
  storage:
    profiles: [files]
  gateway:
    depends_on: !reset []
YAML
export COMPOSE_FILE=$COMPOSE_FILE:profile.yml
expected="invalid backup" reject ./restore.sh archive
docker compose up --detach --wait postgres
sql -c "CREATE TABLE accounts AS SELECT 'fixture' AS name"
./backup.sh minimal
[[ -e minimal/storage.disabled && ! -e minimal/storage.tar ]]
docker compose down --volumes
COMPOSE_PROFILES=files expected="invalid backup" reject ./restore.sh minimal
./restore.sh minimal
docker compose up --detach --wait postgres
test "$(sql -c 'SELECT name FROM accounts')" = fixture
protected
sql -c 'CREATE SCHEMA storage; CREATE TABLE storage.objects(id integer)'
expected="Storage metadata exists" reject ./backup.sh unsafe
