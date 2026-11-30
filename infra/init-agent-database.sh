#!/bin/sh
set -eu

psql --host postgres --username postgres --dbname postgres --set ON_ERROR_STOP=on \
    --set agent_password="$AGENT_DB_PASSWORD" <<'SQL'
SELECT pg_advisory_lock(80410207);
SELECT format('CREATE ROLE studio_agents LOGIN PASSWORD %L', :'agent_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'studio_agents') \gexec
SELECT 'CREATE DATABASE studio_agents OWNER studio_agents'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'studio_agents') \gexec
REVOKE CONNECT ON DATABASE studio_agents FROM PUBLIC;
SQL
