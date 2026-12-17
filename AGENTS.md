# baseveo-infra

Baseveo deployment configuration. No application code here.

## Commands

- `docker compose -f compose/docker-compose.yml config --quiet`: validates the configuration (requires `compose/.env`, see `compose/.env.example`)
- `compose/backup.sh [folder]` and `compose/restore.sh <folder>`: back up and restore the database and storage files of the Compose stack
- `bash compose/check-roles.sh`: Postgres users, owners of the internal objects and the `baseveo_guard` event triggers, on a fresh volume and on an upgraded one (local Docker only)
- `bash compose/check-upgrade.sh <postgres image> <previous tag>`: upgrade of a previous release in place and restore of both backups, with the real services and CLIs of the sibling checkouts (local Docker only)
- CI (`.github/workflows/check.yml`, on every push to `main` and every pull request): `docker compose config` with `compose/.env.example`, alone and with `compose/docker-compose.production.yml`, then the stack's Postgres started alone, where each extension of the image is enabled and used, then `compose/check-roles.sh`
- DCO (`.github/workflows/dco.yml`, on every pull request): fails if a commit is not signed off by its own author; rules in `CONTRIBUTING.md` of `Baseveo/.github`
- Security (`.github/workflows/security.yml`, on every push to `main`, every pull request and every Monday): gitleaks on the whole history and zizmor on the workflows, through the workflow shared in `Baseveo/.github` and pinned to one of its commits; false positives of gitleaks go in `.gitleaksignore`

## Conventions

- One folder per tool: `compose/`, then `helm/` and `terraform/` when they arrive.
- Only the gateway is exposed publicly (in production, only Caddy in front of it); the other services stay on the internal network.
- Fixed internal ports: gateway 8000, auth 8001, rest 8002, realtime 8003, storage 8004, meta 8005.
- No versioned secrets: only `.env.example` files.
- `compose/postgres/initdb/10-baseveo-users.sh` is the only place that creates users, sets owners and installs the guard, and stays idempotent: it runs on a fresh volume, on upgrades and after every restore. `baseveo-cli/internal/stack/10-baseveo-users.sh` is an identical copy.
