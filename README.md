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

Remplacer chaque valeur de `compose/.env` : `openssl rand -hex 24` pour `POSTGRES_PASSWORD`, `API_DB_PASSWORD`, `AUTH_DB_PASSWORD` et `REALTIME_DB_PASSWORD` (ils entrent dans une URL), `openssl rand -base64 48` pour `ANON_KEY`, `SERVICE_ROLE_KEY` et les cinq `*_SERVICE_SECRET`.

`JWT_SIGNING_KEY` et `JWT_PUBLIC_KEYS` forment la paire de clés hybride, ML-DSA-65 et Ed25519, qui signe les jetons d'accès (décision 0015). OpenSSL ne sait pas la produire : le service auth l'imprime, prête à coller dans `compose/.env`. Seul auth reçoit la clé privée ; auth, le gateway et realtime reçoivent les clés publiques.

```bash
docker run --rm $(docker build -q ../baseveo-auth) generate-signing-key
```

`MFA_ENCRYPTION_KEY` chiffre les secrets des seconds facteurs TOTP (décision 0023) : `openssl rand -base64 32`, ou `generate-mfa-key` du service auth. Vide, le second facteur est désactivé. La perdre rend inutilisables tous les facteurs enregistrés. `ANONYMOUS_SIGN_IN_ENABLED=true` ouvre la connexion anonyme.

Pour changer de clé sans déconnecter personne : mettre la nouvelle clé dans `JWT_SIGNING_KEY`, et dans `JWT_PUBLIC_KEYS` la nouvelle clé publique suivie de l'ancienne, séparées par une virgule ; relancer la pile ; retirer l'ancienne clé publique une durée d'access token plus tard (15 minutes par défaut). Puis :

```bash
docker compose -f compose/docker-compose.yml up --build -d
```

Seul le gateway est publié, sur http://localhost:8000. Les autres services ne sont joignables que sur le réseau Compose. Chacun n'accepte en plus que les requêtes portant son propre secret, que seul le gateway connaît avec lui.

## Utilisateurs Postgres

Aucun service ne se connecte en superutilisateur. Au premier démarrage, sur un volume vide, `compose/postgres/initdb/10-baseveo-users.sh` crée les rôles `anon`, `authenticated` et `service_role`, puis trois utilisateurs :

- `baseveo_api` (rest, storage, meta) : propriétaire de la base, donc du schéma `public` et de ce que Studio y crée. L'éditeur SQL de Studio agit avec cet utilisateur : il ne lit ni le schéma `auth`, ni les fichiers du serveur, et ne lance aucun programme.
- `baseveo_auth` (auth) : propriétaire du seul schéma `auth`.
- `baseveo_realtime` (realtime) : agit en `baseveo_api`, avec en plus l'attribut `REPLICATION` qu'exige la réplication logique.

Le superutilisateur `baseveo` (`POSTGRES_PASSWORD`) ne sert qu'à ce script et à l'administration.

### Mettre à niveau un volume créé avant ces utilisateurs

Sur un volume existant, Postgres ne relance pas ses scripts d'initialisation. Ajouter les trois mots de passe à `compose/.env`, puis, avec la pile arrêtée sauf Postgres :

```bash
docker compose -f compose/docker-compose.yml up -d postgres
docker compose -f compose/docker-compose.yml exec postgres bash /docker-entrypoint-initdb.d/10-baseveo-users.sh
docker compose -f compose/docker-compose.yml up --build -d
```

Le script crée les utilisateurs et leur transfère les schémas, tables, vues, séquences, fonctions, types et la publication du superutilisateur, en gardant les droits déjà accordés ; les objets des extensions restent à leur propriétaire. Il peut être relancé sans risque, par exemple pour changer les mots de passe après les avoir modifiés dans `compose/.env`.

## Essayer

Créer une table protégée par RLS (exemple complet dans `baseveo-rest/README.md`), avec l'utilisateur `baseveo_api`, comme le fait Studio :

```bash
docker compose -f compose/docker-compose.yml exec -T postgres psql -U baseveo_api -d baseveo <<'SQL'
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
