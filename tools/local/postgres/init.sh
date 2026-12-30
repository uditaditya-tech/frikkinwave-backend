#!/bin/bash
# Runs once, when a Postgres volume is new. Gives each service its own database
# and login, so Postgres itself stops one from reading another's tables.
set -euo pipefail

psql -v ON_ERROR_STOP=1 -v pw="$PGBOUNCER_PASSWORD" <<'SQL'
-- PgBouncer looks up password hashes through this function and nothing else.
CREATE ROLE pgbouncer LOGIN PASSWORD :'pw';
CREATE SCHEMA pgbouncer AUTHORIZATION postgres;
CREATE FUNCTION pgbouncer.get_auth(login text) RETURNS TABLE (username name, password text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT rolname, rolpassword FROM pg_authid WHERE rolname = login AND rolcanlogin AND NOT rolsuper
$$;
REVOKE ALL ON FUNCTION pgbouncer.get_auth(text) FROM PUBLIC;
GRANT USAGE ON SCHEMA pgbouncer TO pgbouncer;
GRANT EXECUTE ON FUNCTION pgbouncer.get_auth(text) TO pgbouncer;
REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
GRANT CONNECT ON DATABASE postgres TO pgbouncer;
SQL

for service in $SERVICES; do
    password_variable="${service^^}_DB_PASSWORD"
    psql -v ON_ERROR_STOP=1 -v name="$service" -v pw="${!password_variable}" <<'SQL'
CREATE ROLE :"name" LOGIN PASSWORD :'pw';
CREATE DATABASE :"name" OWNER :"name";
REVOKE ALL ON DATABASE :"name" FROM PUBLIC;
SQL
done
