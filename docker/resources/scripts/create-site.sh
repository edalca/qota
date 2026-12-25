#!/bin/bash
set -euo pipefail
cd /home/frappe/frappe-bench

: "${SITE_NAME:?SITE_NAME is required}"
if [[ ! "$SITE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
  echo "SITE_NAME must be a site directory name." >&2
  exit 1
fi

site_dir="sites/$SITE_NAME"
pending="sites/.create-site-$SITE_NAME.pending"
exec 9>"sites/.create-site-$SITE_NAME.lock"
flock 9

if [[ -L "$site_dir" || -L "$site_dir/site_config.json" || -L "$pending" ]]; then
  echo "Site directory, site configuration and provisioning marker must not be symlinks." >&2
  exit 1
fi
if [[ -f "$site_dir/site_config.json" && ! -e "$pending" ]]; then
  echo "Site $SITE_NAME already exists. Skipping creation."
  exit 0
fi
if [[ -e "$site_dir" || -e "$pending" ]]; then
  echo "Site directory $site_dir exists and provisioning is incomplete." >&2
  exit 1
fi

: "${DB_HOST:?DB_HOST is required to create a site}"
DB_PORT="${DB_PORT:-3306}"
if [[ ! "$DB_PORT" =~ ^[0-9]{1,5}$ ]] || ((10#$DB_PORT < 1 || 10#$DB_PORT > 65535)); then
  echo "DB_PORT must be a port between 1 and 65535." >&2
  exit 1
fi

case "${ENABLE_SCHEDULER:-1}" in
  0 | 1) ;;
  *) echo "ENABLE_SCHEDULER must be 0 or 1." >&2; exit 1 ;;
esac
for flag in DEVELOPER_MODE MUTE_EMAILS PAUSE_SCHEDULER; do
  case "${!flag:-}" in
    "" | 0 | 1) ;;
    *) echo "$flag must be 0 or 1." >&2; exit 1 ;;
  esac
done

for key in DB_ROOT_PASSWORD ADMIN_PASSWORD; do
  file_key="${key}_FILE"
  if [[ -n "${!file_key:-}" && -n "${!key:-}" ]]; then
    echo "Set either $file_key or $key." >&2
    exit 1
  fi
  if [[ -n "${!file_key:-}" ]]; then
    if [[ ! -f "${!file_key}" || ! -r "${!file_key}" || ! -s "${!file_key}" ]]; then
      echo "$file_key must name a readable, non-empty secret file." >&2
      exit 1
    fi
  elif [[ -z "${!key:-}" ]]; then
    echo "$file_key or $key is required to create a site." >&2
    exit 1
  fi
done

read -r -a apps <<< "${INSTALL_APPS:-qota}"
if (( ${#apps[@]} == 0 )); then
  echo "INSTALL_APPS must list at least one application." >&2
  exit 1
fi
app_args=()
for app in "${apps[@]}"; do
  if [[ ! "$app" =~ ^[a-z][a-z0-9_]*$ || ! -d "apps/$app/$app" ]] ||
      ! grep -Fxq -- "$app" sites/apps.txt; then
    echo "App $app is unavailable in this image." >&2
    exit 1
  fi
  app_args+=("--install-app=$app")
done

echo "Waiting for MariaDB at $DB_HOST:$DB_PORT."
for attempt in {1..60}; do
  if timeout 2 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$DB_HOST" "$DB_PORT" 2>/dev/null; then
    break
  fi
  if [[ "$attempt" = 60 ]]; then
    echo "MariaDB is unavailable." >&2
    exit 1
  fi
  sleep 2
done

(umask 077; touch "$pending")
echo "Creating site $SITE_NAME."
# Call Frappe's CLI in-process so credentials never enter process arguments or bench.log.
if ! (
  cd sites
  ../env/bin/python - "$SITE_NAME" "$DB_HOST" "$((10#$DB_PORT))" \
    "${DB_ROOT_USERNAME:-root}" "${MARIADB_USER_HOST_LOGIN_SCOPE:-%}" "${app_args[@]}" <<'PYTHON'
import os
import sys
from pathlib import Path

from frappe.commands.site import new_site


def secret(name):
    if path := os.environ.get(f"{name}_FILE"):
        value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    else:
        value = os.environ[name]
    if not value:
        raise ValueError("Empty site provisioning secret")
    return value


site, host, port, user, login_scope, *apps = sys.argv[1:]
new_site.main(
    args=[
        site,
        "--db-host", host,
        "--db-port", port,
        "--db-root-username", user,
        "--db-root-password", secret("DB_ROOT_PASSWORD"),
        "--admin-password", secret("ADMIN_PASSWORD"),
        "--mariadb-user-host-login-scope", login_scope,
        "--set-default",
        *apps,
    ],
    prog_name="bench new-site",
)
PYTHON
) >/dev/null 2>&1; then
  echo "Site creation failed. Inspect the site and database before clearing the provisioning marker." >&2
  exit 1
fi

if [[ "${ENABLE_SCHEDULER:-1}" == 1 ]]; then
  bench --site "$SITE_NAME" enable-scheduler
else
  bench --site "$SITE_NAME" disable-scheduler
fi

if [[ -n "${DEVELOPER_MODE:-}" || -n "${MUTE_EMAILS:-}" || -n "${PAUSE_SCHEDULER:-}" || "${ENABLE_SCHEDULER:-1}" == 0 ]]; then
  env/bin/python - "$site_dir/site_config.json" <<'PYTHON'
import json
import os
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
if (dev := os.environ.get("DEVELOPER_MODE", "")) != "":
    cfg["developer_mode"] = int(dev)
if (mute := os.environ.get("MUTE_EMAILS", "")) != "":
    cfg["mute_emails"] = int(mute)
if (pause := os.environ.get("PAUSE_SCHEDULER", "")) != "":
    cfg["pause_scheduler"] = int(pause)
if os.environ.get("ENABLE_SCHEDULER", "1") == "0":
    cfg["disable_scheduler"] = 1
tmp = cfg_path.with_name(f".{cfg_path.name}.tmp")
tmp.write_text(json.dumps(cfg, indent=1, sort_keys=True) + "\n", encoding="utf-8")
os.chmod(tmp, 0o600)
os.replace(tmp, cfg_path)
PYTHON
fi

rm -- "$pending"
echo "Site $SITE_NAME created."
