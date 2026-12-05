# baseveo-infra

Configuration de déploiement de Baseveo. Pas de code applicatif ici.

## Commandes

- `docker compose -f compose/docker-compose.yml config --quiet` : valide la configuration (demande `compose/.env`, voir `compose/.env.example`)
- CI (`.github/workflows/check.yml`, à chaque push sur `main` et pull request) : `docker compose config` avec `compose/.env.example`

## Conventions

- Un dossier par outil : `compose/`, puis `helm/` et `terraform/` quand ils arrivent.
- Seul le gateway est exposé publiquement ; les autres services restent sur le réseau interne.
- Ports internes fixes : gateway 8000, auth 8001, rest 8002, realtime 8003, storage 8004, meta 8005.
- Aucun secret versionné : uniquement des `.env.example`.
