#!/bin/sh
# Brings the nasphotos.app server up to date with this repository: the upload relay
# (relay/relay.py), its systemd unit, and the website (site/). Run as root on the server,
# with the full 40-char commit to install and the 64-char SHA-256 of that commit's relay.py:
#
#   sh update.sh COMMIT RELAY_SHA256
#
# Nothing is taken from whatever happens to be on main: the commit is fetched by its full id
# and the relay must match the checksum, or nothing changes. Keeps the previous relay as
# relay.py.old and automatically rolls back if /health fails after restart. Also closes SSH
# (port 22): the server is looked after from the Hetzner console, and the relay sees every
# connect code. To open it again: ufw allow 22/tcp
set -eu
commit=${1:?give the commit to install}
want=${2:?give the SHA-256 of relay.py}

case "$commit" in
  *[!0-9a-f]*|"") echo "not a 40-char lowercase hex commit id"; exit 1 ;;
esac
if [ "${#commit}" -ne 40 ]; then
  echo "commit id must be 40 hex characters"
  exit 1
fi
case "$want" in
  *[!0-9a-f]*|"") echo "not a 64-char lowercase hex SHA-256"; exit 1 ;;
esac
if [ "${#want}" -ne 64 ]; then
  echo "SHA-256 must be 64 hex characters"
  exit 1
fi

DUMBPIPE_VER="0.40.2"
DUMBPIPE_URL="https://github.com/n0-computer/dumbpipe/releases/download/v${DUMBPIPE_VER}/dumbpipe-v${DUMBPIPE_VER}-linux-x86_64.tar.gz"
DUMBPIPE_SHA256="25823c4fb7d10430740a1b57111108c6950c2eb901874a7ebd894bda5894089d"

work=$(mktemp -d)
cleanup() { rm -rf "$work"; }
trap cleanup EXIT
trap 'exit 1' INT TERM

# Run by hand, wait for any automatic deploy (server/deploy.sh holds this lock and calls us itself).
if [ -z "${UPDATE_SRC:-}" ] && command -v flock >/dev/null 2>&1; then
  mkdir -p /var/lib/nasphotos
  exec 8>/var/lib/nasphotos/deploy.lock
  flock -w 900 8 || { echo "an automatic deploy is still running"; exit 1; }
fi

# deploy.sh passes the files it has just verified against the release signature (UPDATE_SRC),
# so nothing is downloaded again; run by hand, the commit is fetched from GitHub.
if [ -n "${UPDATE_SRC:-}" ]; then
  src=$UPDATE_SRC
  [ -f "$src/relay/relay.py" ] || { echo "UPDATE_SRC has no relay/relay.py"; exit 1; }
else
  curl -fsSL -o "$work/repo.tgz" "https://codeload.github.com/nasphotos/nas-photos/tar.gz/$commit"
  mkdir "$work/src"
  tar xzf "$work/repo.tgz" -C "$work/src" --strip-components 1
  src="$work/src"
fi
printf '%s  %s\n' "$want" "$src/relay/relay.py" | sha256sum -c - || { echo "relay.py does not match: nothing changed"; exit 1; }

# Install or upgrade the link program the relay dials each NAS with, verified by checksum.
have_ver=$(/usr/local/bin/dumbpipe --version 2>/dev/null || true)
case "$have_ver" in
  *"$DUMBPIPE_VER"*) ;;
  *)
    curl -fsSL -o "$work/dumbpipe.tgz" "$DUMBPIPE_URL"
    printf '%s  %s\n' "$DUMBPIPE_SHA256" "$work/dumbpipe.tgz" | sha256sum -c -
    mkdir "$work/dumbpipe"
    tar xzf "$work/dumbpipe.tgz" -C "$work/dumbpipe"
    install -m 0755 "$work/dumbpipe/dumbpipe" /usr/local/bin/dumbpipe
    echo "link program installed"
    ;;
esac
echo "link program: $(/usr/local/bin/dumbpipe --version)"

# Every check that can fail runs before anything is changed, so a bad commit leaves the server as it was.
python3 -m py_compile "$src/relay/relay.py"
if [ -f "$src/server/Caddyfile" ]; then
  sed 's/__DOMAIN__/nasphotos.app/g' "$src/server/Caddyfile" > "$work/Caddyfile"
  if command -v caddy >/dev/null 2>&1; then
    caddy validate --config "$work/Caddyfile" --adapter caddyfile >/dev/null \
      || { echo "PROBLEM: the new Caddyfile is not valid: relay, site and Caddy unchanged"; exit 1; }
  fi
fi
# The relay must be able to start the link program as its own user.
if ! runuser -u relay -- /usr/local/bin/dumbpipe --version >/dev/null 2>&1; then
  echo "PROBLEM: the relay user cannot run the link program: relay, site and Caddy unchanged"
  exit 1
fi
echo "relay can run the link program"
if [ -d "$src/site" ]; then
  site_src="$src/site"
elif [ -d "$src/store/site" ]; then
  site_src="$src/store/site"
else
  echo "PROBLEM: no site directory in archive: relay, site and Caddy unchanged"
  exit 1
fi
mkdir -p /opt/nasphotos-relay

unit_changed=0
had_old_unit=0
if [ -f "$src/server/nasphotos-relay.service" ]; then
  if [ ! -f /etc/systemd/system/nasphotos-relay.service ] || ! cmp -s "$src/server/nasphotos-relay.service" /etc/systemd/system/nasphotos-relay.service; then
    if [ -f /etc/systemd/system/nasphotos-relay.service ]; then
      cp /etc/systemd/system/nasphotos-relay.service /etc/systemd/system/nasphotos-relay.service.old
      had_old_unit=1
    fi
    install -m 0644 "$src/server/nasphotos-relay.service" /etc/systemd/system/nasphotos-relay.service
    systemctl daemon-reload
    unit_changed=1
    echo "relay systemd unit updated"
  fi
fi

relay_updated=0
had_old=0
if [ ! -f /opt/nasphotos-relay/relay.py ] || ! cmp -s "$src/relay/relay.py" /opt/nasphotos-relay/relay.py; then
  if [ -f /opt/nasphotos-relay/relay.py ]; then
    cp /opt/nasphotos-relay/relay.py /opt/nasphotos-relay/relay.py.old
    had_old=1
  fi
  install -m 0755 "$src/relay/relay.py" /opt/nasphotos-relay/relay.py.new
  mv -f /opt/nasphotos-relay/relay.py.new /opt/nasphotos-relay/relay.py
  relay_updated=1
fi

check_health() {
  i=0
  while [ "$i" -lt 10 ]; do
    if curl -fsS -o /dev/null http://127.0.0.1:8080/health; then
      return 0
    fi
    sleep 1
    i=$((i + 1))
  done
  return 1
}

restart_ok=1
if [ "$relay_updated" -eq 1 ] || [ "$unit_changed" -eq 1 ]; then
  if systemctl restart nasphotos-relay; then
    echo "relay restarted"
  else
    echo "PROBLEM: systemctl restart nasphotos-relay failed"
    restart_ok=0
  fi
else
  echo "relay already current"
fi

if [ "$restart_ok" -ne 1 ] || ! check_health; then
  echo "PROBLEM: relay /health failed after restart"
  rolled=0
  if [ "$unit_changed" -eq 1 ] && [ "$had_old_unit" -eq 1 ]; then
    echo "rolling back to /etc/systemd/system/nasphotos-relay.service.old"
    install -m 0644 /etc/systemd/system/nasphotos-relay.service.old /etc/systemd/system/nasphotos-relay.service
    systemctl daemon-reload
    rolled=1
  fi
  if [ "$relay_updated" -eq 1 ] && [ "$had_old" -eq 1 ]; then
    echo "rolling back to /opt/nasphotos-relay/relay.py.old"
    install -m 0755 /opt/nasphotos-relay/relay.py.old /opt/nasphotos-relay/relay.py.new
    mv -f /opt/nasphotos-relay/relay.py.new /opt/nasphotos-relay/relay.py
    rolled=1
  fi
  if [ "$rolled" -eq 1 ]; then
    if systemctl restart nasphotos-relay && check_health; then
      echo "rollback succeeded: previous relay is healthy"
    else
      echo "CRITICAL: rollback relay is ALSO unhealthy"
    fi
  fi
  exit 1
fi
echo "relay health 200"

# Deploy Caddyfile if present and changed, validating first and rolling back on reload failure.
if [ -f "$work/Caddyfile" ]; then
  if [ ! -f /etc/caddy/Caddyfile ] || ! cmp -s "$work/Caddyfile" /etc/caddy/Caddyfile; then
    had_old_caddy=0
    if [ -f /etc/caddy/Caddyfile ]; then
      cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.old
      had_old_caddy=1
    fi
    install -m 0644 "$work/Caddyfile" /etc/caddy/Caddyfile.new
    mv -f /etc/caddy/Caddyfile.new /etc/caddy/Caddyfile
    if systemctl reload caddy; then
      echo "caddy config updated"
    else
      echo "PROBLEM: caddy reload failed"
      if [ "$had_old_caddy" -eq 1 ]; then
        install -m 0644 /etc/caddy/Caddyfile.old /etc/caddy/Caddyfile
        systemctl reload caddy || true
      fi
      exit 1
    fi
  fi
fi

# Deploy site atomically via versioned release directory + symlink swap (no 404 window).
mkdir -p /srv/site-releases
rel="/srv/site-releases/${commit}-$(date +%s)-$$"
rm -rf "$rel"
mkdir -p "$rel"
cp -R "$site_src/." "$rel/"
if [ -d /srv/site ] && [ ! -L /srv/site ]; then
  # One-time migration from directory to symlink: keep a temporary backup next door.
  rm -rf /srv/site.pre-symlink
  mv /srv/site /srv/site.pre-symlink
  ln -s "$rel" /srv/site
  rm -rf /srv/site.pre-symlink
else
  ln -sfn "$rel" /srv/site.next
  mv -Tf /srv/site.next /srv/site
fi
# Prune old site releases beyond the 3 newest.
ls -1dt /srv/site-releases/* 2>/dev/null | tail -n +4 | xargs -r rm -rf
echo "site updated: $(ls /srv/site | wc -l) entries"

# SSH: no password logins, and the port closed (the Hetzner console still works).
if ufw status | grep -Eq '^22/tcp[[:space:]].*ALLOW'; then
  ufw delete allow 22/tcp >/dev/null
  echo "ssh port closed"
fi
mkdir -p /etc/ssh/sshd_config.d
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/10-nasphotos.conf
if sshd -t; then
  systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
else
  echo "PROBLEM: sshd -t failed; not reloading sshd"
  exit 1
fi
echo "installed commit $commit"
