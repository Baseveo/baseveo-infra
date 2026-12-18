#!/usr/bin/env bash
# Checks, without starting anything, that the MFA keys reach the auth service only, and that a
# keyring mounted from a file (docker-compose.mfa-keys-file.yml) never shows in the resolved
# configuration. Fixture values only: nothing here is a real key.
set -euo pipefail
cd "$(dirname "$0")"
unset COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_PROFILES COMPOSE_PATH_SEPARATOR COMPOSE_DISABLE_ENV_FILE
unset MFA_ENCRYPTION_KEY MFA_ENCRYPTION_KEYS MFA_ENCRYPTION_KEY_ID MFA_ENCRYPTION_KEYS_HOST_FILE
keyring=$(mktemp)
trap 'rm -f "$keyring"' EXIT

config() {
  docker compose -f docker-compose.yml -f docker-compose.production.yml "$@" \
    --env-file .env.example --env-file ci.env config --format json
}
fail() {
  echo "$1" >&2
  exit 1
}

# Unset, every MFA setting is empty: second factors stay off, as before.
config | jq -e '.services.auth.environment | [.MFA_ENCRYPTION_KEY, .MFA_ENCRYPTION_KEYS, .MFA_ENCRYPTION_KEY_ID] == ["", "", ""]' \
  >/dev/null || fail "MFA settings are not empty by default"

export MFA_ENCRYPTION_KEY=fixture-legacy-key MFA_ENCRYPTION_KEYS=2027:fixture-new-key MFA_ENCRYPTION_KEY_ID=2027
config | jq -e '
  (.services.auth.environment | .MFA_ENCRYPTION_KEY == env.MFA_ENCRYPTION_KEY
    and .MFA_ENCRYPTION_KEYS == env.MFA_ENCRYPTION_KEYS and .MFA_ENCRYPTION_KEY_ID == env.MFA_ENCRYPTION_KEY_ID)
  and ([.services | to_entries[] | select(.key != "auth") | .value.environment // {} | to_entries[]
    | .value | tostring | select(contains("fixture-legacy-key") or contains("fixture-new-key"))] | length == 0)
' >/dev/null || fail "the MFA keys do not reach auth only"

# From a file, the keyring is a secret of auth alone, and its content stays out of the output.
unset MFA_ENCRYPTION_KEYS
echo "2027:fixture-file-key" >"$keyring"
export MFA_ENCRYPTION_KEYS_HOST_FILE=$keyring
resolved=$(config -f docker-compose.mfa-keys-file.yml)
jq -e '
  .services.auth.environment.MFA_ENCRYPTION_KEYS_FILE == "/run/secrets/mfa_encryption_keys"
  and (.services.auth.secrets | map(.source)) == ["mfa_encryption_keys"]
  and ([.services | to_entries[] | select(.key != "auth") | .value.secrets // [] | length] | add) == 0
' <<<"$resolved" >/dev/null || fail "the keyring file is not a secret of auth alone"
if grep -q fixture-file-key <<<"$resolved"; then
  fail "the keyring content shows in the resolved configuration"
fi

unset MFA_ENCRYPTION_KEYS_HOST_FILE
if config -f docker-compose.mfa-keys-file.yml >/dev/null 2>&1; then
  fail "the keyring overlay resolves without MFA_ENCRYPTION_KEYS_HOST_FILE"
fi
echo "MFA keys reach auth only; a keyring file stays out of the configuration"
