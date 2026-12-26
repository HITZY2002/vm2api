#!/bin/sh
set -eu

ROOT="${KIN_PROJECT_ROOT:-/opt/vm2api}"
IMAGE_BIN="/opt/vm2api/image-bin"
mkdir -p "$ROOT/data"
# Modes:
#   (default)  leader boot: take the data-dir lock, refresh shared binaries, exec the server.
#   standby    KIN_STANDBY=1 without its activation marker: a blue/green standby boots next to the
#              leader. It neither locks nor touches shared files; the server takes the lock when it
#              is activated and calls `vm2api-entrypoint sync` once the old controller has exited.
#   sync       refresh shared binaries only (caller already holds the lock); prints WRAP_CHANGED=0|1.
MODE="${1:-run}"
STANDBY=0
if [ "$MODE" = run ] && [ "${KIN_STANDBY:-}" = 1 ]; then
  if [ -z "${KIN_STANDBY_ACTIVE_FILE:-}" ] || [ ! -f "$KIN_STANDBY_ACTIVE_FILE" ]; then
    STANDBY=1
  fi
fi
# A blue/green install (an activation marker exists) runs only through deploy/bluegreen/bg-deploy.sh.
# A container started the single-container way (plain `docker compose up -d`) would contend with the
# active colour for the lock and the shared files, so it refuses to start.
if [ "$MODE" = run ] && [ "${KIN_STANDBY:-}" != 1 ]; then
  for marker in "$ROOT"/data/run/bg-active-*; do
    [ -e "$marker" ] || continue
    echo "vm2api_bluegreen_install: this install runs blue/green ($(basename "$marker")); deploy with deploy/bluegreen/bg-deploy.sh, not docker compose up." >&2
    echo "vm2api_bluegreen_install: to go back to a single container, see docs/BLUEGREEN.md (rollback)." >&2
    exit 78
  done
fi
if [ "$MODE" = run ] && [ "$STANDBY" = 0 ]; then
  # Take the controller startup lock before replacing any shared binaries or configuration.
  exec 9<"$ROOT/data"
  flock -n -E 75 9 || {
    rc=$?
    if [ "$rc" = 75 ]; then
      echo 'vm2api_control_plane_already_running: stop the other controller first' >&2
    fi
    exit "$rc"
  }
fi
case "$MODE" in run|sync) ;; *) echo "unsupported entrypoint mode" >&2; exit 64 ;; esac
[ "$ROOT" = /opt/vm2api ] || { echo 'unsupported runtime root' >&2; exit 78; }
env_lc() {
  printf '%s' "${1:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]'
}

# True when any setting brings Node back (legacy pure Node, or kin-gateway hosting a Node child):
# KIN_LEGACY_NODE=1, KIN_GATEWAY_ENABLED off (0/false/no), KIN_CONTROL_PLANE=node, any KIN_ROUTE_OWNER_<GROUP>=node,
# KIN_SCHEDULER_TOPOLOGY_OWNER=node, or a narrowed dataplane (KIN_RUST_DATAPLANE_MODE other than
# all, e.g. off, or KIN_RUST_DATAPLANE_PLATFORMS other than all), which hands inference to Node.
node_fallback_requested() {
  case "$(env_lc "${KIN_LEGACY_NODE:-}")" in 1|true|yes) return 0 ;; esac
  case "$(env_lc "${KIN_GATEWAY_ENABLED:-}")" in 0|false|no) return 0 ;; esac
  [ "$(env_lc "${KIN_CONTROL_PLANE:-}")" = node ] && return 0
  [ "$(env_lc "${KIN_SCHEDULER_TOPOLOGY_OWNER:-}")" = node ] && return 0
  if env | grep -Eq '^KIN_ROUTE_OWNER_[^=]+=[[:space:]]*[Nn][Oo][Dd][Ee][[:space:]]*$'; then
    return 0
  fi
  dp_platforms="$(env_lc "${KIN_RUST_DATAPLANE_PLATFORMS:-}")"
  if [ -n "$dp_platforms" ]; then
    case "$dp_platforms" in all|'*') return 1 ;; esac
    return 0
  fi
  case "$(env_lc "${KIN_RUST_DATAPLANE_MODE:-}")" in ''|all|'*') return 1 ;; esac
  return 0
}
if node_fallback_requested; then
  echo 'vm2api: this image requires the Rust control plane and native App Server' >&2
  exit 78
fi
# Mounted older releases may still have unused executables. The only allowed
# Codex server adapter is the local script pinned in this image.
unset KIN_API_KERNEL_BIN KIN_KERNEL_BIN KIN_WRAP_CLI_ROOT
export KIN_AUTO_SYNC_WRAP=0 KIN_CODEX_KERNEL_MODE=per-slot KIN_CODEX_REQUIRE_VM=1
export VM2_NATIVE_ONLY=1 VM2_NATIVE_WARMUP=1
export KIN_CODEX_KERNEL_BIN="$ROOT/bin/kin-codex-kernel"
export KIN_GATEWAY_BIN="$ROOT/bin/kin-gateway"
export KIN_CONTROL_PLANE=rust KIN_SCHEDULER_TOPOLOGY_OWNER=rust
export KIN_RUST_DATAPLANE_MODE=all KIN_RUST_DATAPLANE_PLATFORMS=all
ensure_bin() {
  src="$IMAGE_BIN/$1"
  dest="$ROOT/bin/$1"
  [ -f "$src" ] && [ -x "$src" ] || { echo "vm2api: missing $1" >&2; exit 78; }
  if [ -x "$dest" ] && [ ! -L "$dest" ] && cmp -s "$src" "$dest"; then return; fi
  tmp=$(mktemp "$ROOT/bin/.install.XXXXXXXX")
  cp "$src" "$tmp"
  chmod 755 "$tmp"
  mv -fT "$tmp" "$dest"
}
WRAP_CHANGED=0
if [ "$STANDBY" = 0 ]; then
  mkdir -p "$ROOT/vms" "$ROOT/bin" "$ROOT/config" "$ROOT/share" "$ROOT/store"
  for f in /opt/vm2api/image-config/*; do
    [ -f "$f" ] || continue
    dest="$ROOT/config/$(basename "$f")"
    [ -f "$dest" ] || cp -n "$f" "$dest"
  done
  for name in kin-proxy kin-egress kin-slot-gate kin-worker kin-redact kin-gateway kin-codex-kernel kin-oauth-auth kin-computer; do
    ensure_bin "$name"
  done
  rm -f "$ROOT/bin/kin-scheduler" "$ROOT/bin/kin-scheduler.new"

  # Install only trusted, build-time artifacts into the shared read-only guest mount.
  guest_dir="$ROOT/data/run/slot-guest-bin"
  mkdir -p "$guest_dir"
  native="$guest_dir/vm2-codex-0.179.0"
  for rel in start.py codex-package.json bin/codex-app-server bin/codex-code-mode-host bin/codex-exec-server codex-resources/bwrap codex-path/rg; do
    src="$ROOT/adapter/official/$rel"
    dest="$native/$rel"
    mkdir -p "$(dirname "$dest")"
    if ! cmp -s "$src" "$dest"; then
      tmp=$(mktemp "$native/.install.XXXXXXXX")
      cp "$src" "$tmp"
      case "$rel" in
        *.py|*.json) chmod 644 "$tmp" ;;
        *) chmod 755 "$tmp" ;;
      esac
      mv -f "$tmp" "$dest"
    fi
  done
  chmod 755 "$native" "$native/bin" "$native/codex-path" "$native/codex-resources"
fi
if [ "$MODE" = sync ]; then
  echo "WRAP_CHANGED=$WRAP_CHANGED"
  exit 0
fi

if [ ! -S /var/run/docker.sock ]; then
  echo "vm2api: /var/run/docker.sock not mounted; slot create/start will fail." >&2
fi
env_get_file() {
  name="$1"
  file="$2"
  [ -f "$file" ] || return 0
  grep -E "^${name}=" "$file" 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d "'" | tr -d '"' | tr -d '\r'
}

env_upsert_if_empty() {
  name="$1"
  value="$2"
  file="$3"
  [ -n "$file" ] || return 0
  if [ -f "$file" ]; then
    current="$(env_get_file "$name" "$file")"
    if [ -n "$current" ]; then
      return 0
    fi
    if grep -qE "^${name}=" "$file"; then
      sed -i "s|^${name}=.*|${name}=${value}|" "$file"
    else
      printf '%s=%s\n' "$name" "$value" >>"$file"
    fi
  fi
}

rand_hex() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  fi
}

ENVF="${ROOT}/.env"
if [ -z "${VM2API_ADMIN_USER:-}" ]; then
  VM2API_ADMIN_USER=admin
  export VM2API_ADMIN_USER
  env_upsert_if_empty VM2API_ADMIN_USER admin "$ENVF"
fi
if [ -z "${VM2API_ADMIN_PASSWORD:-}" ]; then
  # Never seed a publicly known password on a panel that may be bound to 0.0.0.0 (#4436).
  # A generated password is only safe if the operator can read it back afterwards, so it must
  # land in a file that survives this container. Under the one-click installer $ENVF is the
  # host's .env (written before the container starts); under a hand-written docker compose
  # the host .env is only injected through env_file and no such file exists in here — a
  # generated password would then live in this process alone and change on every restart,
  # locking the operator out. Refuse to start instead and say exactly what to set.
  if [ -f "$ENVF" ] && [ -w "$ENVF" ]; then
    VM2API_ADMIN_PASSWORD="$(rand_hex | cut -c1-32)"
    export VM2API_ADMIN_PASSWORD
    env_upsert_if_empty VM2API_ADMIN_PASSWORD "$VM2API_ADMIN_PASSWORD" "$ENVF"
    echo "vm2api: VM2API_ADMIN_PASSWORD was empty; generated a unique admin password." >&2
    echo "vm2api: read it with: grep '^VM2API_ADMIN_PASSWORD=' ${ENVF}" >&2
  else
    echo "vm2api: VM2API_ADMIN_PASSWORD is empty and ${ENVF} is not writable from this" >&2
    echo "vm2api: container, so a generated password could not be read back and would change" >&2
    echo "vm2api: on every restart. Set VM2API_ADMIN_PASSWORD in the .env on the host (the" >&2
    echo "vm2api: file docker compose passes through env_file) and start again. Pick your own" >&2
    echo "vm2api: value, for example: openssl rand -hex 16" >&2
    exit 1
  fi
fi
if [ -z "${VM2API_API_KEY:-}" ] && [ -z "${KIN_API_KEY:-}" ]; then
  VM2API_API_KEY="$(rand_hex)"
  export VM2API_API_KEY
  env_upsert_if_empty VM2API_API_KEY "$VM2API_API_KEY" "$ENVF"
  echo "vm2api: generated VM2API_API_KEY (empty in env)." >&2
fi
if [ -z "${VM2API_DB_SECRET:-}" ] && [ -z "${KIN_DB_SECRET:-}" ]; then
  VM2API_DB_SECRET="$(rand_hex)"
  export VM2API_DB_SECRET
  env_upsert_if_empty VM2API_DB_SECRET "$VM2API_DB_SECRET" "$ENVF"
fi

if [ "$STANDBY" = 0 ]; then
  export VM2API_BOOTSTRAP_LOCK_FD=9 VM2API_BOOTSTRAP_WRAP_CHANGED="$WRAP_CHANGED"
fi

# Fail-closed SQLite retirement guard (v2.0.0+ is PostgreSQL 18 only):
# 1. Explicit VM2API_DB_DRIVER=sqlite in env or .env is rejected immediately (exit 78).
# 2. Unmigrated legacy SQLite database file (data/kin.db or .local/arm64/data/kin.db) with
#    no explicit PG config in env/.env is rejected instead of booting an empty PG instance.
ENV_DB_DRIVER="$(env_get_file VM2API_DB_DRIVER "$ENVF")"
EFF_DB_DRIVER="$(printf '%s' "${VM2API_DB_DRIVER:-${ENV_DB_DRIVER:-postgres}}" | tr '[:upper:]' '[:lower:]')"
LEGACY_SQLITE_FILE=""
custom_db="${KIN_DB_PATH:-}"
case "$custom_db" in
  '' | /*) ;;
  *) custom_db="$ROOT/${custom_db#./}" ;;
esac
for candidate in "$custom_db" "${KIN_DATA_DIR:+$KIN_DATA_DIR/kin.db}" "$ROOT/data/kin.db" "$ROOT/.local/arm64/data/kin.db"; do
  if [ -n "$candidate" ] && [ -f "$candidate" ]; then
    LEGACY_SQLITE_FILE="$candidate"
    break
  fi
done

fail_sqlite_retired() {
  echo "vm2api: ERROR: $1" >&2
  echo "vm2api: SQLite runtime was removed in v2.0.0. Choose one of the following options:" >&2
  echo "  1) Migrate to PostgreSQL 18 + Redis 8 (recommended):" >&2
  echo "     curl -fsSL https://raw.githubusercontent.com/dofastted/vm2api/main/deploy/install.sh | sudo bash -s -- upgrade --migrate-pg" >&2
  echo "  2) Stay pinned on the last SQLite release (SQLITE_LAST_TAG):" >&2
  echo "     curl -fsSL https://raw.githubusercontent.com/dofastted/vm2api/main/deploy/install.sh | sudo bash -s -- upgrade --keep-sqlite" >&2
  exit 78
}

if [ "$EFF_DB_DRIVER" = "sqlite" ] || [ "$EFF_DB_DRIVER" = "sqlite3" ]; then
  fail_sqlite_retired "VM2API_DB_DRIVER=${EFF_DB_DRIVER} is no longer supported."
fi

if [ -n "$LEGACY_SQLITE_FILE" ]; then
  EXPLICIT_PG=0
  if [ "$EFF_DB_DRIVER" = "postgres" ] && [ -n "${ENV_DB_DRIVER:-}" ]; then
    EXPLICIT_PG=1
  elif [ "${VM2API_DB_DRIVER:-}" = "postgres" ] && [ -n "${DATABASE_URL:-}${VM2API_DATABASE_URL:-}" ]; then
    EXPLICIT_PG=1
  elif [ -n "${DATABASE_URL:-}" ] || [ -n "${VM2API_DATABASE_URL:-}" ] \
    || [ -n "$(env_get_file DATABASE_URL "$ENVF")" ] \
    || [ -n "$(env_get_file VM2API_DATABASE_URL "$ENVF")" ]; then
    EXPLICIT_PG=1
  fi
  if [ "$EXPLICIT_PG" != 1 ]; then
    if [ "$LEGACY_SQLITE_FILE" = "$custom_db" ] && [ "$custom_db" != "$ROOT/data/kin.db" ]; then
      echo "vm2api: KIN_DB_PATH names that file. If PostgreSQL already holds your data, remove KIN_DB_PATH from .env and start again." >&2
    fi
    fail_sqlite_retired "unmigrated SQLite database detected (${LEGACY_SQLITE_FILE}) with no explicit PostgreSQL configuration in .env."
  fi
fi

# Wait briefly for PostgreSQL readiness so cold container boots never race PG init
if [ -n "${DATABASE_URL:-}" ] || [ -n "${VM2API_DATABASE_URL:-}" ] || [ -n "${DATABASE_HOST:-}" ] || [ -n "${PGHOST:-}" ]; then
  if command -v pg_isready >/dev/null 2>&1; then
    pg_url="${VM2API_DATABASE_URL:-${DATABASE_URL:-}}"
    pg_ready=0
    if [ -n "$pg_url" ]; then
      i=0
      while [ "$i" -lt 25 ]; do
        if pg_isready -d "$pg_url" >/dev/null 2>&1; then
          pg_ready=1
          break
        fi
        i=$((i + 1))
        sleep 1
      done
    else
      pg_host="${DATABASE_HOST:-${PGHOST:-127.0.0.1}}"
      pg_port="${DATABASE_PORT:-${PGPORT:-5432}}"
      pg_user="${DATABASE_USER:-${PGUSER:-vm2api}}"
      i=0
      while [ "$i" -lt 25 ]; do
        if pg_isready -h "$pg_host" -p "$pg_port" -U "$pg_user" >/dev/null 2>&1; then
          pg_ready=1
          break
        fi
        i=$((i + 1))
        sleep 1
      done
    fi
    if [ "$pg_ready" != 1 ]; then
      echo "vm2api: PostgreSQL not ready after 25s pre-wait; continuing to control-plane startup." >&2
    fi
  fi
fi
cd /opt/vm2api
GATEWAY="$KIN_GATEWAY_BIN"
if [ "$STANDBY" = 1 ]; then GATEWAY="$IMAGE_BIN/kin-gateway"; fi
[ -x "$GATEWAY" ] || { echo 'vm2api: missing gateway' >&2; exit 78; }
: "${MALLOC_ARENA_MAX:=2}"
export MALLOC_ARENA_MAX
exec "$GATEWAY"
