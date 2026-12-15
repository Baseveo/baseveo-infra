#!/usr/bin/env bash
# Checks the production Caddyfile with fixture values: the API's host name sends only the public
# API to the gateway, never /meta/v1 nor Studio, and Studio has a host name of its own, behind
# the dashboard password. Needs Docker, for Caddy's own reading of the file.
set -euo pipefail
cd "$(dirname "$0")/.."
docker run --rm \
  -e BASEVEO_DOMAIN=api.example.com -e STUDIO_DOMAIN=studio.example.com -e ACME_EMAIL=admin@example.com \
  -e DASHBOARD_USERNAME=admin -e DASHBOARD_PASSWORD_HASH=fixture -e 'DASHBOARD_ALLOWED_IPS=0.0.0.0/0 ::/0' \
  -v "$PWD/compose/caddy/Caddyfile:/etc/caddy/Caddyfile:ro" \
  caddy:2 caddy adapt --config /etc/caddy/Caddyfile 2>/dev/null |
  jq -e '
    def site($host): [.apps.http.servers[].routes[] | select(.match[0].host == [$host])];
    (site("api.example.com") | [.. | .dial? // empty] | unique) == ["gateway:8000"]
    and (site("api.example.com") | [.. | .path? // empty | .[]] | index("/meta/v1") == null)
    and (site("studio.example.com") | [.. | .dial? // empty] | unique) == ["studio:8080"]
    and (site("studio.example.com") | [.. | .handler? // empty] | index("authentication") != null)
  ' >/dev/null || { echo "Unexpected routes in compose/caddy/Caddyfile" >&2; exit 1; }
