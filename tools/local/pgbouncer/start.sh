#!/bin/sh
set -eu
umask 077
sed "s/@DB_HOST@/$DB_HOST/" /etc/frikkinwave/pgbouncer.ini > /tmp/pgbouncer.ini
printf '"pgbouncer" "%s"\n' "$PGBOUNCER_PASSWORD" > /tmp/userlist.txt
exec pgbouncer /tmp/pgbouncer.ini
