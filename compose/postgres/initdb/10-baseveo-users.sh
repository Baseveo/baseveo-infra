#!/usr/bin/env bash
# Creates the database users the services connect as, none of them a superuser, and hands
# them the objects they own. The superuser named by POSTGRES_USER is then only used here.
#
#   baseveo_api       rest, storage and meta. Owns the database, so the schema rest exposes
#                     and everything Studio creates in it. Member of the three request roles.
#   baseveo_auth      auth. Owns the auth schema and nothing else: no other service reads it.
#   baseveo_realtime  realtime. Acts as baseveo_api, plus the REPLICATION attribute that
#                     logical replication needs; baseveo_api does not get it.
#   baseveo_authenticator
#                     the requests of rest, storage and realtime. NOINHERIT and a member of
#                     the three request roles only: a RESET ROLE in a project's policy or
#                     function returns to it, never to baseveo_api. rest, storage and realtime
#                     check this at start-up. baseveo_api and baseveo_realtime only run their
#                     migrations and the services' own queries.
#
# The postgres image runs this once, on an empty volume. Every step is idempotent, so the same
# script upgrades a volume created before these users existed, and sets their passwords again
# (see the README).
set -euo pipefail

: "${API_DB_PASSWORD:?API_DB_PASSWORD is required}"
: "${AUTH_DB_PASSWORD:?AUTH_DB_PASSWORD is required}"
: "${REALTIME_DB_PASSWORD:?REALTIME_DB_PASSWORD is required}"
: "${AUTHENTICATOR_DB_PASSWORD:?AUTHENTICATOR_DB_PASSWORD is required}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv api_password API_DB_PASSWORD
\getenv auth_password AUTH_DB_PASSWORD
\getenv realtime_password REALTIME_DB_PASSWORD
\getenv authenticator_password AUTHENTICATOR_DB_PASSWORD
\getenv database POSTGRES_DB

BEGIN;

-- The roles each request runs as. Created here, so that no service needs CREATEROLE; the
-- services' own migrations find them and skip their CREATE ROLE.
SELECT format('CREATE ROLE %I NOLOGIN', name)
FROM unnest(ARRAY['anon', 'authenticated']) AS name
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
\gexec
SELECT 'CREATE ROLE service_role NOLOGIN BYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'service_role')
\gexec

SELECT format('CREATE ROLE %I', name)
FROM unnest(ARRAY['baseveo_api', 'baseveo_auth', 'baseveo_realtime', 'baseveo_authenticator']) AS name
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
\gexec
-- Attributes are set on every run, so an upgraded or hand-edited user ends up the same.
ALTER ROLE baseveo_api LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'api_password';
ALTER ROLE baseveo_auth LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'auth_password';
ALTER ROLE baseveo_realtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE REPLICATION NOBYPASSRLS PASSWORD :'realtime_password';
ALTER ROLE baseveo_authenticator LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'authenticator_password';

-- The requests of rest, storage and realtime switch from baseveo_authenticator to one of these,
-- and can reach nothing else.
GRANT anon, authenticated, service_role TO baseveo_authenticator;

-- The migrations of rest, storage and realtime run GRANT anon, authenticated, service_role TO
-- CURRENT_USER, which needs the admin option.
GRANT anon, authenticated, service_role TO baseveo_api WITH ADMIN OPTION;

-- realtime runs the same role migration as rest and storage, and creates the publication that
-- Studio later adds tables to: as baseveo_api, everything it creates belongs to baseveo_api.
GRANT baseveo_api TO baseveo_realtime;
ALTER ROLE baseveo_realtime SET role = 'baseveo_api';

-- The database owner owns the public schema (pg_database_owner) and may create schemas.
SELECT format('ALTER DATABASE %I OWNER TO baseveo_api', :'database')
\gexec
-- auth creates its schema with CREATE SCHEMA IF NOT EXISTS, which needs CREATE on the database
-- even when the schema exists.
SELECT format('GRANT CREATE ON DATABASE %I TO baseveo_auth', :'database')
\gexec

CREATE SCHEMA IF NOT EXISTS auth AUTHORIZATION baseveo_auth;

-- On a volume created before these users, the superuser owns the services' objects: hand
-- them over. Objects of extensions stay with the extension, and sequences owned by a column
-- follow their table. On an empty volume nothing matches.
DO $$
DECLARE
    item record;
BEGIN
    FOR item IN
        SELECT namespace.nspname AS name,
               CASE namespace.nspname WHEN 'auth' THEN 'baseveo_auth' ELSE 'baseveo_api' END AS owner
        FROM pg_namespace AS namespace
        WHERE namespace.nspowner = current_user::regrole
          AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
          AND namespace.nspname NOT LIKE 'pg\_%'
    LOOP
        EXECUTE format('ALTER SCHEMA %I OWNER TO %I', item.name, item.owner);
    END LOOP;

    FOR item IN
        SELECT relation.oid::regclass AS name,
               CASE relation.relkind
                   WHEN 'v' THEN 'VIEW'
                   WHEN 'm' THEN 'MATERIALIZED VIEW'
                   WHEN 'f' THEN 'FOREIGN TABLE'
                   WHEN 'S' THEN 'SEQUENCE'
                   ELSE 'TABLE'
               END AS kind,
               CASE namespace.nspname WHEN 'auth' THEN 'baseveo_auth' ELSE 'baseveo_api' END AS owner
        FROM pg_class AS relation
        JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        WHERE relation.relowner = current_user::regrole
          AND relation.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
          AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
          AND namespace.nspname NOT LIKE 'pg\_%'
          AND NOT EXISTS (
              SELECT FROM pg_depend AS dependency
              WHERE dependency.classid = 'pg_class'::regclass AND dependency.objid = relation.oid
                AND dependency.deptype IN ('e', 'a', 'i')
          )
    LOOP
        EXECUTE format('ALTER %s %s OWNER TO %I', item.kind, item.name, item.owner);
    END LOOP;

    FOR item IN
        SELECT function.oid::regprocedure AS name,
               CASE namespace.nspname WHEN 'auth' THEN 'baseveo_auth' ELSE 'baseveo_api' END AS owner
        FROM pg_proc AS function
        JOIN pg_namespace AS namespace ON namespace.oid = function.pronamespace
        WHERE function.proowner = current_user::regrole
          AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
          AND namespace.nspname NOT LIKE 'pg\_%'
          AND NOT EXISTS (
              SELECT FROM pg_depend AS dependency
              WHERE dependency.classid = 'pg_proc'::regclass AND dependency.objid = function.oid
                AND dependency.deptype = 'e'
          )
    LOOP
        EXECUTE format('ALTER ROUTINE %s OWNER TO %I', item.name, item.owner);
    END LOOP;

    -- Enums, domains, ranges and standalone composite types; a table's row type follows it.
    FOR item IN
        SELECT type.oid::regtype AS name,
               CASE type.typtype WHEN 'd' THEN 'DOMAIN' ELSE 'TYPE' END AS kind,
               CASE namespace.nspname WHEN 'auth' THEN 'baseveo_auth' ELSE 'baseveo_api' END AS owner
        FROM pg_type AS type
        JOIN pg_namespace AS namespace ON namespace.oid = type.typnamespace
        LEFT JOIN pg_class AS relation ON relation.oid = type.typrelid
        WHERE type.typowner = current_user::regrole
          AND type.typtype IN ('c', 'd', 'e', 'r')
          AND (type.typrelid = 0 OR relation.relkind = 'c')
          AND namespace.nspname NOT IN ('pg_catalog', 'information_schema')
          AND namespace.nspname NOT LIKE 'pg\_%'
          AND NOT EXISTS (
              SELECT FROM pg_depend AS dependency
              WHERE dependency.classid = 'pg_type'::regclass AND dependency.objid = type.oid
                AND dependency.deptype = 'e'
          )
    LOOP
        EXECUTE format('ALTER %s %s OWNER TO %I', item.kind, item.name, item.owner);
    END LOOP;

    FOR item IN
        SELECT publication.pubname AS name
        FROM pg_publication AS publication
        WHERE publication.pubowner = current_user::regrole
    LOOP
        EXECUTE format('ALTER PUBLICATION %I OWNER TO baseveo_api', item.name);
    END LOOP;
END
$$;

-- rest's first migration sets these for the user that runs it. On an upgraded volume that was
-- the superuser, so tables Studio creates from now on would not be granted to service_role.
ALTER DEFAULT PRIVILEGES FOR ROLE baseveo_api IN SCHEMA public GRANT ALL ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE baseveo_api IN SCHEMA public GRANT ALL ON SEQUENCES TO service_role;

COMMIT;
SQL
