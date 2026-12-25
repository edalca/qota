#!/bin/bash
set -euo pipefail
cd /home/frappe/frappe-bench

: "${DB_HOST:?DB_HOST is required}"
: "${REDIS_CACHE:?REDIS_CACHE is required}"
: "${REDIS_QUEUE:?REDIS_QUEUE is required}"

port() {
  if [[ ! "$2" =~ ^[0-9]{1,5}$ ]] || ((10#$2 < 1 || 10#$2 > 65535)); then
    echo "$1 must be a port between 1 and 65535." >&2
    return 1
  fi
  printf '%s\n' "$((10#$2))"
}

redis_url() {
  local url="$2" host_port
  if [[ "$url" != *://* ]]; then
    url="redis://$url"
  fi
  host_port="${url#*://}"
  host_port="${host_port%%[/?#]*}"
  host_port="${host_port##*@}"
  if [[ ! "$url" =~ ^rediss?:// || ! "$host_port" =~ ^(\[[^]]+\]|[^:[:space:]]+)(:([0-9]{1,5}))?$ ]]; then
    echo "$1 must be a valid Redis endpoint." >&2
    return 1
  fi
  port "$1" "${BASH_REMATCH[3]:-6379}" >/dev/null || return 1
  printf '%s\n' "$url"
}

temporary=""
trap '
  if [[ -n "$temporary" ]]; then rm -f -- "$temporary"; fi
' EXIT

write_file() {
  local path="$1" mode="$2"
  temporary="$(mktemp "${path%/*}/.${path##*/}.XXXXXX")"
  cat > "$temporary"
  if [[ ! -L "$path" ]] && cmp -s -- "$temporary" "$path" && [[ "$(stat -c %a -- "$path")" == "$mode" ]]; then
    rm -- "$temporary"
  else
    chmod "$mode" "$temporary"
    sync -d "$temporary"
    mv -fT -- "$temporary" "$path"
  fi
  temporary=""
}

validate_asset_manifest() {
  jq -es '
    select(length == 1) | .[] | select(type == "object" and length > 0)
    | all(.[]; type == "string" and startswith("/assets/")
      and (startswith("/assets//") | not)
      and (split("/") | index("..") | not)
      and (explode | all(. >= 32 and . != 127)))
  ' "$1" >/dev/null
}

decode_asset_reference() {
  local LC_ALL=C path="${1#/assets/}" decoded="" octet
  case "$path" in *\?* | *\#*) return 1 ;; esac

  # Resolve the URL path once, as it is decoded for a request.
  while [[ "$path" == *%* ]]; do
    decoded+="${path%%\%*}"
    path="${path#*%}"
    if [[ ! "$path" =~ ^[0-9a-fA-F]{2} || "${path:0:2}" == 00 ]]; then
      return 1
    fi
    printf -v octet '%b' "\\x${path:0:2}"
    decoded+="$octet"
    path="${path:2}"
  done
  decoded+="$path"
  case "/$decoded/" in
    *//* | */../* | */./* | *\\* | *[[:cntrl:]]*) return 1 ;;
  esac
  printf '%s' "$decoded"
}

resolve_asset_file() {
  local root="$1" relative_path="$2" file
  if ! IFS= read -r -d '' file < <(realpath -ze -- "${root%/}/$relative_path" 2>/dev/null); then
    printf 'Asset file is missing or unreachable: %q\n' "$relative_path" >&2
    return 1
  fi
  if [[ "$file" != "${root%/}/"* && "$file" != "/home/frappe/frappe-bench/apps/"*"/public/"* ]]; then
    printf 'Asset path escapes bench asset trees: %q\n' "$relative_path" >&2
    return 1
  fi
  if [[ ! -f "$file" || ! -r "$file" ]]; then
    printf 'Expected a readable asset file: %q\n' "$relative_path" >&2
    return 1
  fi
}

validate_baked_assets() {
  local baked_root="$1" name manifest reference relative_path
  shift
  if [[ ! -d "$baked_root" || ! -r "$baked_root" || ! -x "$baked_root" ]]; then
    echo "Compiled assets directory $baked_root must exist and be readable." >&2
    return 1
  fi
  if [[ ! -L sites/assets ]] || [[ "$(realpath -e -- sites/assets 2>/dev/null || true)" != "$baked_root" ]]; then
    echo "sites/assets must link to $baked_root." >&2
    return 1
  fi

  for name in "$@"; do
    manifest="${baked_root}/${name}"
    if [[ ! -f "$manifest" || ! -r "$manifest" ]]; then
      printf 'Missing asset manifest: %s\n' "$manifest" >&2
      return 1
    fi
    # jq can replace malformed UTF-8 bytes, so also verify the raw input round trip.
    if ! jq -Rrsj '.' "$manifest" | cmp -s -- "$manifest" - ||
      ! validate_asset_manifest "$manifest"; then
      printf 'Invalid asset manifest: %s\n' "$name" >&2
      return 1
    fi
    while IFS= read -r reference; do
      if ! relative_path="$(decode_asset_reference "$reference")"; then
        printf 'Unsafe asset path in %s: %q\n' "$name" "$reference" >&2
        return 1
      fi
      resolve_asset_file "$baked_root" "$relative_path"
    done < <(jq -r '.[]' "$manifest")
  done
}

db_port="$(port DB_PORT "${DB_PORT:-3306}")"
socketio_port="$(port SOCKETIO_PORT "${SOCKETIO_PORT:-9000}")"
redis_cache="$(redis_url REDIS_CACHE "$REDIS_CACHE")"
redis_queue="$(redis_url REDIS_QUEUE "$REDIS_QUEUE")"
redis_socketio="$(redis_url REDIS_SOCKETIO "${REDIS_SOCKETIO:-$REDIS_QUEUE}")"

if [[ -n "${REDIS_PASSWORD_FILE:-}" ]]; then
  if [[ ! -f "$REDIS_PASSWORD_FILE" || ! -r "$REDIS_PASSWORD_FILE" || ! -s "$REDIS_PASSWORD_FILE" ]]; then
    echo "REDIS_PASSWORD_FILE must name a readable, non-empty secret file." >&2
    exit 1
  fi
fi

webserver_port=""
if [[ -n "${WEBSERVER_PORT:-}" ]]; then
  webserver_port="$(port WEBSERVER_PORT "$WEBSERVER_PORT")"
fi
case "${PAUSE_SCHEDULER:-}" in
  "" | 0 | 1) ;;
  *) echo "PAUSE_SCHEDULER must be 0 or 1." >&2; exit 1 ;;
esac
if [[ "$DB_HOST" =~ [[:space:][:cntrl:]/] || "${WEBSERVER_HOST:-}" =~ [[:space:][:cntrl:]] ]]; then
  echo "DB_HOST and WEBSERVER_HOST must contain valid host addresses." >&2
  exit 1
fi

exec 9>sites/.qota-configure.lock
flock 9

config_path=sites/common_site_config.json
if [[ -L "$config_path" || ( -e "$config_path" && ! -f "$config_path" ) ]]; then
  echo "common_site_config.json must be a regular file." >&2
  exit 1
fi

# Build common_site_config.json in-process so Redis credentials never enter process arguments.
config="$(
  CONFIG_REDIS_CACHE="$redis_cache" \
  CONFIG_REDIS_QUEUE="$redis_queue" \
  CONFIG_REDIS_SOCKETIO="$redis_socketio" \
  CONFIG_REDIS_PASSWORD_FILE="${REDIS_PASSWORD_FILE:-}" \
  CONFIG_DB_HOST="$DB_HOST" \
  CONFIG_DB_PORT="$db_port" \
  CONFIG_SOCKETIO_PORT="$socketio_port" \
  CONFIG_WEBSERVER_HOST="${WEBSERVER_HOST:-}" \
  CONFIG_WEBSERVER_PORT="$webserver_port" \
  CONFIG_PAUSE_SCHEDULER="${PAUSE_SCHEDULER:-}" \
  env/bin/python - "$config_path" <<'PYTHON'
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

cfg_file = Path(sys.argv[1])
raw = json.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.is_file() else {}
if not isinstance(raw, dict):
    sys.exit("common_site_config.json must contain a JSON object.")

password = None
if pw_file := os.environ.get("CONFIG_REDIS_PASSWORD_FILE"):
    password = Path(pw_file).read_text(encoding="utf-8").rstrip("\r\n")
    if not password:
        sys.exit("REDIS_PASSWORD_FILE is empty.")


def with_password(url: str) -> str:
    if not password:
        return url
    parts = urlsplit(url)
    if parts.password is not None or parts.username is not None:
        return url
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f":{quote(password, safe='')}@{host}"
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


raw["db_host"] = os.environ["CONFIG_DB_HOST"]
raw["db_port"] = int(os.environ["CONFIG_DB_PORT"])
raw["socketio_port"] = int(os.environ["CONFIG_SOCKETIO_PORT"])
raw["redis_cache"] = with_password(os.environ["CONFIG_REDIS_CACHE"])
raw["redis_queue"] = with_password(os.environ["CONFIG_REDIS_QUEUE"])
raw["redis_socketio"] = with_password(os.environ["CONFIG_REDIS_SOCKETIO"])

if ws_host := os.environ.get("CONFIG_WEBSERVER_HOST"):
    raw["webserver_host"] = ws_host
if ws_port := os.environ.get("CONFIG_WEBSERVER_PORT"):
    raw["webserver_port"] = int(ws_port)
if (pause := os.environ.get("CONFIG_PAUSE_SCHEDULER")) != "":
    raw["pause_scheduler"] = int(pause)

print(json.dumps(raw, indent=1, sort_keys=True))
PYTHON
)"

if [[ ! -d apps/frappe/frappe || ! -d apps/qota/qota ]]; then
  echo "Frappe and Qota must be present in the image." >&2
  exit 1
fi
apps=()
for path in apps/*; do
  app="${path##*/}"
  if [[ -d "$path/$app" ]]; then
    apps+=("$app")
  fi
done

manifests=(assets.json assets-rtl.json)
validate_baked_assets /home/frappe/frappe-bench/assets "${manifests[@]}"

write_file sites/apps.txt 644 <<< "$(printf '%s\n' "${apps[@]}")"
write_file "$config_path" 600 <<< "$config"

# Invalidate Redis asset cache using the configured URL without exposing credentials in argv.
if ! timeout 5 env/bin/python - "$config_path" <<'PYTHON'
import json
import sys
from pathlib import Path

from redis import Redis

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
try:
    with Redis.from_url(cfg["redis_cache"]) as cache:
        cache.delete("assets_json")
except Exception:
    sys.exit(1)
PYTHON
then
  echo "Could not invalidate the asset cache in Redis." >&2
  exit 1
fi

echo "Bench configuration and image asset manifests are ready."
