#!/bin/sh
# Start or stop a throwaway Postgres 16 and Redis without Docker (for machines and CI
# runners where Docker is not available). Requires the postgresql and redis-server
# packages. Data lives under var/local-services and is disposable.
#
#   scripts/local_services.sh start    # prints the TG_* variables to export
#   scripts/local_services.sh stop
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)/var/local-services"
PGBIN="$(dirname "$(find /usr/lib/postgresql /usr/local/pgsql /opt/homebrew/opt -name initdb -type f 2>/dev/null | sort | tail -n 1)")"
PGPORT=55432
REDISPORT=56379
# Postgres refuses to run as root; fall back to the postgres system user.
as_pg() { if [ "$(id -u)" = "0" ]; then su postgres -c "$1"; else sh -c "$1"; fi; }

case "${1:-}" in
  start)
    mkdir -p "$ROOT"
    [ "$(id -u)" = "0" ] && chown postgres "$ROOT"
    if [ ! -d "$ROOT/pg" ]; then
      as_pg "$PGBIN/initdb -D $ROOT/pg -U postgres --auth=trust -E UTF8 > /dev/null"
    fi
    as_pg "$PGBIN/pg_ctl -D $ROOT/pg -o '-p $PGPORT -c listen_addresses=127.0.0.1 -c unix_socket_directories=$ROOT' -l $ROOT/pg.log -w start" >&2
    psql -h 127.0.0.1 -p $PGPORT -U postgres -tAc "SELECT 1 FROM pg_database WHERE datname='trustguard'" | grep -q 1 \
      || psql -h 127.0.0.1 -p $PGPORT -U postgres -qc "CREATE DATABASE trustguard"
    psql -h 127.0.0.1 -p $PGPORT -U postgres -d trustguard -q -f "$(dirname "$0")/../infra/postgres/init/00_roles.sql" > /dev/null
    redis-server --port $REDISPORT --save '' --appendonly no --daemonize yes --dir "$ROOT" > /dev/null
    cat <<VARS
export TG_DATABASE_URL=postgresql://trustguard_app:trustguard_app@127.0.0.1:$PGPORT/trustguard
export TG_DATABASE_ADMIN_URL=postgresql://trustguard_owner:trustguard_owner@127.0.0.1:$PGPORT/trustguard
export TG_REDIS_URL=redis://127.0.0.1:$REDISPORT/0
VARS
    ;;
  stop)
    as_pg "$PGBIN/pg_ctl -D $ROOT/pg -m fast stop" || true
    redis-cli -p $REDISPORT shutdown nosave 2>/dev/null || true
    ;;
  *) echo "usage: $0 start|stop" >&2; exit 1 ;;
esac
