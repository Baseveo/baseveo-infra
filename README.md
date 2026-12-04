# baseforge-infra

Déploiement de Baseforge : Docker Compose pour le développement local et l'auto-hébergement simple. Les charts Helm et le Terraform viendront ici aussi.

## Prérequis

Tous les repos de services clonés à côté de celui-ci :

```
baseforge/
  baseforge-infra/
  baseforge-gateway/
  baseforge-auth/
  baseforge-rest/
  baseforge-realtime/
  baseforge-storage/
```

## Lancer la pile

```bash
cp compose/.env.example compose/.env
docker compose -f compose/docker-compose.yml up --build
```

Seul le gateway est publié, sur http://localhost:8000. Les autres services ne sont joignables que sur le réseau Compose.

## Vérifier la configuration

```bash
docker compose -f compose/docker-compose.yml config --quiet
```
