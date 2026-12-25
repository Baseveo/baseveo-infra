#!/usr/bin/env bash
# Checks, without starting anything, that the keys of server-rendered applications reach the
# gateway only, and that their settings are empty by default. Fixture values only.
set -euo pipefail
cd "$(dirname "$0")"
unset COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_PROFILES COMPOSE_PATH_SEPARATOR COMPOSE_DISABLE_ENV_FILE
unset SSR_APPLICATION_KEYS SSR_APPLICATION_RATE_LIMIT_PER_MINUTE SSR_APPLICATION_AUTH_RATE_LIMIT_PER_MINUTE
unset SSR_SESSION_INACTIVITY SSR_SESSION_LIFETIME

settings() {
  docker compose -f docker-compose.yml -f docker-compose.production.yml \
    --env-file .env.example --env-file ci.env config --format json |
    jq -c '[(.services.gateway.environment | .SSR_APPLICATION_KEYS, .SSR_APPLICATION_RATE_LIMIT_PER_MINUTE, .SSR_APPLICATION_AUTH_RATE_LIMIT_PER_MINUTE),
      (.services.auth.environment | .SSR_SESSION_INACTIVITY, .SSR_SESSION_LIFETIME),
      ([.services | to_entries[] | select(.key != "gateway") | .value.environment // {} | .[] | tostring | select(contains("fixture-application"))] | length)]'
}
check() {
  if [ "$(settings)" != "$1" ]; then
    echo "$2" >&2
    exit 1
  fi
}

check '["","","","","",0]' "the settings of server-rendered applications are not empty by default"
export SSR_APPLICATION_KEYS=web:fixture-application SSR_APPLICATION_RATE_LIMIT_PER_MINUTE=100
export SSR_APPLICATION_AUTH_RATE_LIMIT_PER_MINUTE=10 SSR_SESSION_INACTIVITY=24h SSR_SESSION_LIFETIME=48h
check '["web:fixture-application","100","10","24h","48h",0]' "the application keys do not reach the gateway alone, or a setting is lost"
echo "Application keys reach the gateway only"
