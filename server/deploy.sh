#!/bin/bash
# Usage: server/deploy.sh [user@host]   (default root@5.78.157.32)
#
# Puts the building, neighborhood and violation-code pages on the shared Hetzner box:
#   /srv/nycdob-pages/app     serve.py, build_data.py, static/ (pages.css + the site's CSS and icons), guides/ (the
#                             site's guide sources, read for their titles), owned by root
#   /srv/nycdob-pages/data    PLUTO cache, pages-<stamp>.sqlite and the current.sqlite symlink (user nycdobpages)
#   /srv/nycdob-pages/logs    weekly refresh logs
#   /opt/nycdob-pages         compose project "nycdob-pages": container nycdob-pages (:8080 on mapsheet_edge)
#   nycdob-pages-refresh.timer  Sundays 05:30 America/New_York
# HTTPS is the box's edge Caddy (/opt/edge, repo coderalert0/hetzner-edge): it routes nycdob.5-78-157-32.sslip.io to
# nycdob-pages:8080. This script never touches it, other apps, or the data folder's contents.
# First install: run server/build_data.py once as nycdobpages (the timer does it weekly), or wait for Sunday.
set -euo pipefail
host="${1:-root@5.78.157.32}"
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/.." && pwd)"

ssh "$host" 'id nycdobpages >/dev/null 2>&1 || useradd --system --home-dir /srv/nycdob-pages --shell /usr/sbin/nologin nycdobpages
mkdir -p /srv/nycdob-pages/app/static /srv/nycdob-pages/app/guides /srv/nycdob-pages/data /srv/nycdob-pages/logs /opt/nycdob-pages
chown nycdobpages:nycdobpages /srv/nycdob-pages/data /srv/nycdob-pages/logs
chmod 755 /srv/nycdob-pages /srv/nycdob-pages/data'

rsync -az "$here/serve.py" "$here/build_data.py" "$host:/srv/nycdob-pages/app/"
rsync -az --delete "$here/static/pages.css" "$repo/assets/site.css" "$repo/assets/icon-32.png" "$repo/assets/icon-180.png" \
  "$repo/assets/icon-512.png" "$repo/assets/og.png" "$repo/assets/app-store-badge.svg" "$host:/srv/nycdob-pages/app/static/"
rsync -az --delete "$repo"/src/pages/*.md "$host:/srv/nycdob-pages/app/guides/"
rsync -az "$here/files/docker-compose.yml" "$host:/opt/nycdob-pages/"
rsync -az "$here/files/nycdob-pages-refresh.service" "$here/files/nycdob-pages-refresh.timer" "$host:/etc/systemd/system/"

ssh "$host" bash -s <<'REMOTE'
set -euo pipefail
chown -R root:root /srv/nycdob-pages/app
chmod -R go-w,a+rX /srv/nycdob-pages/app
systemctl daemon-reload
systemctl enable --now nycdob-pages-refresh.timer >/dev/null
cd /opt/nycdob-pages
printf 'PAGES_UID=%s\nPAGES_GID=%s\n' "$(id -u nycdobpages)" "$(id -g nycdobpages)" > .env
docker network inspect mapsheet_edge >/dev/null 2>&1 || { echo "network mapsheet_edge missing (see coderalert0/hetzner-edge)"; exit 1; }
mkdir -p .docker && { [ -f .docker/config.json ] || echo '{}' > .docker/config.json; }
export DOCKER_CONFIG=/opt/nycdob-pages/.docker
docker compose -p nycdob-pages up -d --force-recreate 2>&1 | tail -3
sleep 3
docker compose -p nycdob-pages ps --format "{{.Service}}: {{.State}} {{.Status}}"
systemctl list-timers nycdob-pages-refresh.timer --no-pager | head -2
REMOTE
curl -s -o /dev/null -w "%{http_code} https://nycdob.5-78-157-32.sslip.io/healthz\n" --retry 3 --retry-delay 2 --retry-all-errors \
  https://nycdob.5-78-157-32.sslip.io/healthz || true
