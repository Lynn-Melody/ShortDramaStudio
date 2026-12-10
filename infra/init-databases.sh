#!/bin/sh
(
    set -eu

    psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
        --set ON_ERROR_STOP=on \
        --set studio_password="$STUDIO_DB_PASSWORD" <<'SQL'
CREATE ROLE studio LOGIN CREATEDB PASSWORD :'studio_password';
CREATE DATABASE studio OWNER studio;
REVOKE CONNECT ON DATABASE studio FROM PUBLIC;
SQL
)
