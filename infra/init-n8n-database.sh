#!/bin/sh
set -eu

psql --host postgres --username postgres --dbname postgres --set ON_ERROR_STOP=on \
    --set n8n_password="$N8N_DB_PASSWORD" <<'SQL'
SELECT pg_advisory_lock(80410208);
SELECT format('CREATE ROLE n8n LOGIN PASSWORD %L', :'n8n_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'n8n') \gexec
SELECT 'CREATE DATABASE n8n OWNER n8n'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'n8n') \gexec
REVOKE CONNECT ON DATABASE n8n FROM PUBLIC;
SQL
