# baseveo-infra

Déploiement de Baseveo : Docker Compose pour l'auto-hébergement simple et le développement des services eux-mêmes. Pour développer une application, `baseveo start` (`baseveo-cli`) lance une pile par projet sans cloner les services. Les charts Helm et le Terraform viendront ici aussi.

## Prérequis

Tous les repos de services clonés à côté de celui-ci :

```
baseveo/
  baseveo-infra/
  baseveo-gateway/
  baseveo-auth/
  baseveo-rest/
  baseveo-realtime/
  baseveo-storage/
  baseveo-meta/
  baseveo-go/        # seulement pour mettre à jour les dépendances des services
```

## Lancer la pile

```bash
cp compose/.env.example compose/.env
chmod 600 compose/.env
```

Remplacer chaque valeur de `compose/.env` : `openssl rand -hex 24` pour `POSTGRES_PASSWORD` (il entre dans une URL), `openssl rand -base64 48` pour `JWT_SECRET`, `ANON_KEY` et `SERVICE_ROLE_KEY`. Puis :

```bash
docker compose -f compose/docker-compose.yml up --build -d
```

Seul le gateway est publié, sur http://localhost:8000. Les autres services ne sont joignables que sur le réseau Compose.

## Essayer

Créer une table protégée par RLS (exemple complet dans `baseveo-rest/README.md`) :

```bash
docker compose -f compose/docker-compose.yml exec -T postgres psql -U baseveo -d baseveo <<'SQL'
CREATE TABLE todos (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner uuid NOT NULL DEFAULT baseveo.user_id(),
    title text NOT NULL
);
ALTER TABLE todos ENABLE ROW LEVEL SECURITY;
GRANT SELECT, INSERT, UPDATE, DELETE ON todos TO authenticated;
CREATE POLICY own_todos ON todos USING (owner = baseveo.user_id()) WITH CHECK (owner = baseveo.user_id());
SQL
```

S'inscrire, se connecter, puis écrire et lire avec le jeton obtenu :

```bash
set -a; . compose/.env; set +a
curl -s localhost:8000/auth/v1/signup -H "apikey: $ANON_KEY" -d '{"email":"alice@example.com","password":"correct horse battery"}'
TOKEN=$(curl -s 'localhost:8000/auth/v1/token?grant_type=password' -H "apikey: $ANON_KEY" -d '{"email":"alice@example.com","password":"correct horse battery"}' | jq -r .access_token)
curl -s localhost:8000/rest/v1/todos -H "apikey: $ANON_KEY" -H "Authorization: Bearer $TOKEN" -d '{"title":"lait"}'
curl -s 'localhost:8000/rest/v1/todos?select=title' -H "apikey: $ANON_KEY" -H "Authorization: Bearer $TOKEN"
```

Un autre utilisateur lit `[]`, un appel avec la seule clé anon reçoit 403, et un appel avec `SERVICE_ROLE_KEY` voit toutes les lignes.

Fichiers : buckets créés avec la clé `service_role`, droits sur les fichiers par politiques sur `storage.objects` (exemples dans `baseveo-storage/README.md`).

```bash
curl -s localhost:8000/storage/v1/bucket -H "apikey: $SERVICE_ROLE_KEY" -d '{"id":"logos","public":true}'
curl -s localhost:8000/storage/v1/object/logos/logo.svg -H "apikey: $SERVICE_ROLE_KEY" -H 'Content-Type: image/svg+xml' --data-binary @logo.svg
curl -s localhost:8000/storage/v1/public/logos/logo.svg   # sans clé : bucket public
```

## Arrêter

```bash
docker compose -f compose/docker-compose.yml down
```

Les données restent dans les volumes `postgres-data` et `storage-data` ; `down -v` les supprime.

## Vérifier la configuration

```bash
docker compose -f compose/docker-compose.yml config --quiet
```

## Licence

Apache-2.0, voir `LICENSE`. Contributions signées avec `git commit -s` (DCO), voir `baseveo-docs/CONTRIBUTING.md`.
