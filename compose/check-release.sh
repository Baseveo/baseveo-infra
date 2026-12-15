#!/usr/bin/env bash
# Resolve a disposable configuration only. No daemon, package or registry access.
set -euo pipefail
cd "$(dirname "$0")/.."
compose=(docker compose --env-file compose/.env.example --env-file compose/ci.env
  -f compose/docker-compose.yml -f compose/docker-compose.production.yml
  -f compose/docker-compose.release.yml)
if BASEVEO_VERSION='' "${compose[@]}" config --quiet >/dev/null 2>&1; then
  echo "Expected an empty release version to be rejected" >&2
  exit 1
fi
export BASEVEO_VERSION=v1.0.0-beta.1
"${compose[@]}" config --format json | python3 -c '
import json, os, sys
services = json.load(sys.stdin)["services"]
for name in "gateway auth rest realtime storage meta studio".split():
    entry = services[name]
    expected = "ghcr.io/baseveo/baseveo-" + name + ":" + os.environ["BASEVEO_VERSION"]
    if entry.get("image") != expected or entry.get("build"):
        sys.exit("Unexpected release configuration for " + name)
if not services["postgres"].get("build") or not services["caddy"].get("ports"):
    sys.exit("Expected the local PostgreSQL build and the production proxy")
for name, entry in services.items():
    if name != "caddy" and any(p.get("host_ip") != "127.0.0.1" for p in entry.get("ports", [])):
        sys.exit("Unexpected public binding on " + name)
for name, volume in [("postgres","postgres-data"), ("storage","storage-data")]:
    if not any(v.get("source") == volume for v in services[name]["volumes"]):
        sys.exit("Missing persistent volume for " + name)
'
