#!/bin/sh
# Local only: runs once when the postgres volume is first created.
# Production (RDS) does the same steps by hand: infra/aws/README.md.
#
# app_owner: owns schemas and tables; used only by migrations.
# app_rw:    used by api and worker; grants come from the migrations (SPEC §5.6).
# keycloak:  owns the separate keycloak database, never the app schemas.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v app_owner_pw="$APP_OWNER_PASSWORD" \
  -v app_rw_pw="$APP_RW_PASSWORD" \
  -v keycloak_pw="$KEYCLOAK_DB_PASSWORD" <<'SQL'
CREATE ROLE app_owner LOGIN PASSWORD :'app_owner_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
CREATE ROLE app_rw    LOGIN PASSWORD :'app_rw_pw'    NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
CREATE ROLE keycloak  LOGIN PASSWORD :'keycloak_pw'  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;

CREATE DATABASE citecheck      OWNER app_owner;
CREATE DATABASE citecheck_test OWNER app_owner;
CREATE DATABASE keycloak       OWNER keycloak;

REVOKE ALL ON DATABASE citecheck      FROM PUBLIC;
REVOKE ALL ON DATABASE citecheck_test FROM PUBLIC;
REVOKE ALL ON DATABASE keycloak       FROM PUBLIC;
GRANT CONNECT ON DATABASE citecheck      TO app_rw;
GRANT CONNECT ON DATABASE citecheck_test TO app_rw;
SQL

# pgvector needs a superuser to install; the migrations only check it exists.
for db in citecheck citecheck_test; do
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$db" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL
done
