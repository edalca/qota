# Docker deployments

## Build and runtime

Build from the repository root. The default source is the public QOTA
repository. A version selects the corresponding stable tag. A full revision
also checks the Git commit. For a local source build, omit the revision and
pass the checked-out version.

```bash
docker build --build-arg QOTA_SOURCE=local \
  --build-arg QOTA_VERSION="$(python3 -c 'from qota import __version__; print(__version__)')" .
```

The build records source information in `build-info.json` in the Bench
directory and compiles assets and translations. Use the same Frappe revision
when comparing candidate builds. A branch can move between builds.

For MariaDB 11.8, configure `utf8mb4`, `utf8mb4_unicode_ci` and
`--innodb-snapshot-isolation=OFF` on the database service. This is the
configuration tested for concurrent financial operations. With snapshot
isolation enabled, a competing update can raise error 1020 when a row
changes before the transaction acquires its lock.

## Compose services

The root Dockerfile builds Frappe v16 and Qota without declaring any `VOLUME`
instructions. Persistence for `/home/frappe/frappe-bench/sites` and
`/home/frappe/frappe-bench/logs` is managed by the operator in Docker Compose
(using any site-appropriate volume names) rather than baked into the image. Use
the same image revision for all services in a deployment. Replace any inline
initialization commands with the following Compose commands, running each setup
job once per deployment:

```yaml
services:
  configurator:
    command: ["/usr/local/bin/configure.sh"]
    volumes:
      - sites:/home/frappe/frappe-bench/sites
      - logs:/home/frappe/frappe-bench/logs
  create-site:
    command: ["/usr/local/bin/create-site.sh"]
    environment:
      INSTALL_APPS: "${INSTALL_APPS:-qota}"
    volumes:
      - sites:/home/frappe/frappe-bench/sites
      - logs:/home/frappe/frappe-bench/logs
    depends_on:
      configurator:
        condition: service_completed_successfully
  backend:
    volumes:
      - sites:/home/frappe/frappe-bench/sites
      - logs:/home/frappe/frappe-bench/logs
    depends_on:
      create-site:
        condition: service_completed_successfully
```

The image entrypoint `/usr/local/bin/main-entrypoint.sh` links
`/home/frappe/frappe-bench/sites/assets` to `/home/frappe/frappe-bench/assets`
before executing the service command. Keep any general `entrypoint` override
cleared in Compose so every service uses this entrypoint and supplies only its
`command` (for example `/usr/local/bin/configure.sh`,
`/usr/local/bin/create-site.sh`, `/usr/local/bin/nginx-entrypoint.sh`, or the
default `/usr/local/bin/backend.sh`). Mount persistent volumes on
`/home/frappe/frappe-bench/sites` and `/home/frappe/frappe-bench/logs` (the
exact volume names are up to your Compose stack, such as `sites`/`logs` or
`qota-sites`/`qota-logs`), and do not mount a separate volume on `sites/assets`.

`configure.sh` reads `DB_HOST`, `REDIS_CACHE` and `REDIS_QUEUE` from the
environment. `DB_PORT` defaults to 3306, `SOCKETIO_PORT` defaults to 9000, and
`REDIS_SOCKETIO` defaults to `REDIS_QUEUE`. Redis endpoints may be written as
`host:port[/db]` or as Redis URLs.

`create-site.sh` uses `SITE_NAME` to identify the site. An existing site skips
creation. For a new site, provide `DB_HOST`, a database root password and an
administrator password. Prefer `DB_ROOT_PASSWORD_FILE` and
`ADMIN_PASSWORD_FILE` pointing to readable, non-empty secret files.
Alternatively, use `DB_ROOT_PASSWORD` and `ADMIN_PASSWORD`. Supply each
password through only one of these options. `DB_PORT` defaults to 3306 and `DB_ROOT_USERNAME` to `root`.
`MARIADB_USER_HOST_LOGIN_SCOPE` defaults to `%` so the other containers can
connect with the site database user.

Set `INSTALL_APPS` to a space-separated list in installation order. It defaults
to `qota`. Qota runs with Frappe alone.
The job checks that the apps are available and passes them to `bench new-site`.
It selects the new site and enables its scheduler by default. Set
`ENABLE_SCHEDULER=0` to disable scheduling on creation. If creation is interrupted
and leaves a site directory, the job reports the incomplete provisioning.
Database upgrades for existing sites are controlled and never automatic at
startup: run `bench --site <site> migrate` explicitly as a separate operational
step.

Compiled bundles and manifests (`assets.json`, `assets-rtl.json`, and app
asset links) are built during `docker build` and stored inside the image at
`/home/frappe/frappe-bench/assets`, outside the persistent `sites` volume.
`ASSETS_PATH` has been removed: Nginx serves `/assets/` directly from
`/home/frappe/frappe-bench/assets/` via `alias`, while Frappe reads
`sites/assets` through the symlink created at startup by `main-entrypoint.sh`.
`configure.sh` verifies that `sites/assets` links to
`/home/frappe/frappe-bench/assets`, validates `assets.json`, `assets-rtl.json`,
and all referenced asset files without copying manifests into the `sites`
volume, and invalidates the Redis key `assets_json`.

When upgrading from an older deployment:

- If a separate volume or bind mount is attached to
  `/home/frappe/frappe-bench/sites/assets`, `main-entrypoint.sh` detects the
  mount conflict, leaves existing data untouched, and stops with an error.
  Remove the `sites/assets` mount from the service configuration and recreate
  the containers.
- If `sites/assets` is a legacy real directory inside the `sites` volume (and
  not a mountpoint), `main-entrypoint.sh` verifies that it is either empty or
  contains only recognized Frappe asset entries (`assets.json`,
  `assets-rtl.json`, `css`, `js`, `locale`, and app links/directories) before
  replacing it with the symlink to `/home/frappe/frappe-bench/assets`.
  Directories containing any unrecognized files or folders, or non-directory
  entries, are left untouched with an error.

Derived images inherit `ENTRYPOINT` and `CMD` unless they override them.
Additional apps are responsible for compatibility with the Qota interfaces
they consume. When building derived assets, keep a single asset tree under
`/home/frappe/frappe-bench/assets`.

## Configuration and upgrades

The configurator accepts `REDIS_PASSWORD_FILE` for Redis URLs without
credentials. The optional `WEBSERVER_HOST`, `WEBSERVER_PORT` and
`PAUSE_SCHEDULER` settings update the shared Bench configuration. Keep
configuration and site data outside the build context. Review the
[site upgrade procedure](upgrading.md) before replacing a running version.
