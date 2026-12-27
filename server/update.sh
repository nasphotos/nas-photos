#!/bin/sh
# Brings the nasphotos.app server up to date with this repository: the upload relay
# (relay/relay.py), its systemd unit, dumbpipe, Caddyfile, and the website (site/).
# Run as root on the server, with the full 40-char commit to install and the 64-char SHA-256 of
# that commit's relay.py:
#
#   sh update.sh COMMIT RELAY_SHA256
#
# Three-phase transactional structure:
#   1. Stage & validate EVERYTHING before touching any live file (downloads with timeouts,
#      dumbpipe tested as the relay user in staging, py_compile, caddy validate, site check).
#   2. Swap changed binaries/configs atomically (.new + mv) with unified rollback of ALL swapped
#      artifacts if relay /health fails, Caddy reload fails, or INT/TERM arrives mid-swap.
#   3. Swap /srv/site atomically and prune old releases without ever deleting the active target.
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
chmod 0755 "$work"

# Rollback tracking flags (only set once a live file is actually swapped).
swapped_dp=0; had_old_dp=0
swapped_unit=0; had_old_unit=0
swapped_relay=0; had_old_relay=0
swapped_caddy=0; had_old_caddy=0
rolled_back=0

check_health() {
  i=0
  while [ "$i" -lt 10 ]; do
    if curl -fsS --connect-timeout 2 --max-time 2 -o /dev/null http://127.0.0.1:8080/health; then
      return 0
    fi
    sleep 1
    i=$((i + 1))
  done
  return 1
}

rollback_all() {
  [ "$rolled_back" -eq 1 ] && return 0
  rolled_back=1
  need_relay=0
  if [ "$swapped_caddy" -eq 1 ] && [ "$had_old_caddy" -eq 1 ]; then
    echo "rolling back /etc/caddy/Caddyfile"
    install -m 0644 /etc/caddy/Caddyfile.old "/etc/caddy/Caddyfile.rb.$$"
    mv -f "/etc/caddy/Caddyfile.rb.$$" /etc/caddy/Caddyfile
    systemctl reload caddy || true
  fi
  if [ "$swapped_unit" -eq 1 ] && [ "$had_old_unit" -eq 1 ]; then
    echo "rolling back /etc/systemd/system/nasphotos-relay.service"
    install -m 0644 /etc/systemd/system/nasphotos-relay.service.old "/etc/systemd/system/nasphotos-relay.service.rb.$$"
    mv -f "/etc/systemd/system/nasphotos-relay.service.rb.$$" /etc/systemd/system/nasphotos-relay.service
    systemctl daemon-reload || true
    need_relay=1
  fi
  if [ "$swapped_relay" -eq 1 ] && [ "$had_old_relay" -eq 1 ]; then
    echo "rolling back /opt/nasphotos-relay/relay.py"
    install -m 0755 /opt/nasphotos-relay/relay.py.old "/opt/nasphotos-relay/relay.py.rb.$$"
    mv -f "/opt/nasphotos-relay/relay.py.rb.$$" /opt/nasphotos-relay/relay.py
    need_relay=1
  fi
  if [ "$swapped_dp" -eq 1 ] && [ "$had_old_dp" -eq 1 ]; then
    echo "rolling back /usr/local/bin/dumbpipe"
    install -m 0755 /usr/local/bin/dumbpipe.old "/usr/local/bin/dumbpipe.rb.$$"
    mv -f "/usr/local/bin/dumbpipe.rb.$$" /usr/local/bin/dumbpipe
    need_relay=1
  fi
  if [ "$need_relay" -eq 1 ]; then
    if systemctl restart nasphotos-relay && check_health; then
      echo "rollback succeeded: previous relay is healthy"
    else
      echo "CRITICAL: rollback relay is ALSO unhealthy"
    fi
  fi
}

cleanup() { rm -rf "$work"; }
trap cleanup EXIT
trap 'echo "PROBLEM: update interrupted; rolling back"; rollback_all; exit 1' INT TERM

# Run by hand, wait for any automatic deploy (server/deploy.sh holds this lock and calls us itself).
if [ -z "${UPDATE_SRC:-}" ] && command -v flock >/dev/null 2>&1; then
  mkdir -p /var/lib/nasphotos
  exec 8>/var/lib/nasphotos/deploy.lock
  flock -w 900 8 || { echo "an automatic deploy is still running"; exit 1; }
fi

# =====================================================================
# PHASE 1: Stage & validate everything before changing any live file.
# =====================================================================
if [ -n "${UPDATE_SRC:-}" ]; then
  src=$UPDATE_SRC
  [ -f "$src/relay/relay.py" ] || { echo "UPDATE_SRC has no relay/relay.py"; exit 1; }
else
  curl -fsSL --connect-timeout 15 --max-time 60 -o "$work/repo.tgz" \
    "https://codeload.github.com/nasphotos/nas-photos/tar.gz/$commit"
  mkdir "$work/src"
  tar xzf "$work/repo.tgz" -C "$work/src" --strip-components 1
  src="$work/src"
fi
printf '%s  %s\n' "$want" "$src/relay/relay.py" | sha256sum -c - || { echo "relay.py does not match: nothing changed"; exit 1; }

python3 -m py_compile "$src/relay/relay.py"

if [ -f "$src/server/Caddyfile" ]; then
  sed 's/__DOMAIN__/nasphotos.app/g' "$src/server/Caddyfile" > "$work/Caddyfile"
  if command -v caddy >/dev/null 2>&1; then
    caddy validate --config "$work/Caddyfile" --adapter caddyfile >/dev/null \
      || { echo "PROBLEM: the new Caddyfile is not valid: nothing changed"; exit 1; }
  fi
fi

if [ -d "$src/site" ]; then
  site_src="$src/site"
elif [ -d "$src/store/site" ]; then
  site_src="$src/store/site"
else
  echo "PROBLEM: no site directory in archive: nothing changed"
  exit 1
fi

# Stage dumbpipe if version differs, and verify the relay user can execute it BEFORE touching /usr/local/bin/dumbpipe.
need_dp=0
have_ver=$(/usr/local/bin/dumbpipe --version 2>/dev/null || true)
case "$have_ver" in
  *"$DUMBPIPE_VER"*)
    if ! runuser -u relay -- /usr/local/bin/dumbpipe --version >/dev/null 2>&1; then
      echo "PROBLEM: the relay user cannot run /usr/local/bin/dumbpipe: nothing changed"
      exit 1
    fi
    ;;
  *)
    need_dp=1
    curl -fsSL --connect-timeout 15 --max-time 60 -o "$work/dumbpipe.tgz" "$DUMBPIPE_URL"
    printf '%s  %s\n' "$DUMBPIPE_SHA256" "$work/dumbpipe.tgz" | sha256sum -c -
    mkdir -m 0755 "$work/dumbpipe"
    tar xzf "$work/dumbpipe.tgz" -C "$work/dumbpipe"
    chmod 0755 "$work/dumbpipe/dumbpipe"
    if ! runuser -u relay -- "$work/dumbpipe/dumbpipe" --version >/dev/null 2>&1; then
      echo "PROBLEM: staged dumbpipe cannot be run by relay user: nothing changed"
      exit 1
    fi
    ;;
esac
echo "pre-flight checks passed"

# =====================================================================
# PHASE 2: Atomic swaps + live health & reload verification (transactional).
# =====================================================================
mkdir -p /opt/nasphotos-relay

if [ "$need_dp" -eq 1 ]; then
  if [ -f /usr/local/bin/dumbpipe ]; then
    cp /usr/local/bin/dumbpipe /usr/local/bin/dumbpipe.old
    had_old_dp=1
  fi
  install -m 0755 "$work/dumbpipe/dumbpipe" "/usr/local/bin/dumbpipe.new.$$"
  mv -f "/usr/local/bin/dumbpipe.new.$$" /usr/local/bin/dumbpipe
  swapped_dp=1
  echo "link program installed: $(/usr/local/bin/dumbpipe --version)"
else
  echo "link program: $have_ver"
fi

if [ -f "$src/server/nasphotos-relay.service" ]; then
  if [ ! -f /etc/systemd/system/nasphotos-relay.service ] || ! cmp -s "$src/server/nasphotos-relay.service" /etc/systemd/system/nasphotos-relay.service; then
    if [ -f /etc/systemd/system/nasphotos-relay.service ]; then
      cp /etc/systemd/system/nasphotos-relay.service /etc/systemd/system/nasphotos-relay.service.old
      had_old_unit=1
    fi
    install -m 0644 "$src/server/nasphotos-relay.service" "/etc/systemd/system/nasphotos-relay.service.new.$$"
    mv -f "/etc/systemd/system/nasphotos-relay.service.new.$$" /etc/systemd/system/nasphotos-relay.service
    systemctl daemon-reload
    swapped_unit=1
    echo "relay systemd unit updated"
  fi
  systemctl is-enabled nasphotos-relay >/dev/null 2>&1 || systemctl enable nasphotos-relay
fi

if [ ! -f /opt/nasphotos-relay/relay.py ] || ! cmp -s "$src/relay/relay.py" /opt/nasphotos-relay/relay.py; then
  if [ -f /opt/nasphotos-relay/relay.py ]; then
    cp /opt/nasphotos-relay/relay.py /opt/nasphotos-relay/relay.py.old
    had_old_relay=1
  fi
  install -m 0755 "$src/relay/relay.py" "/opt/nasphotos-relay/relay.py.new.$$"
  mv -f "/opt/nasphotos-relay/relay.py.new.$$" /opt/nasphotos-relay/relay.py
  swapped_relay=1
fi

restart_ok=1
if [ "$swapped_relay" -eq 1 ] || [ "$swapped_unit" -eq 1 ] || [ "$swapped_dp" -eq 1 ]; then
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
  rollback_all
  exit 1
fi
echo "relay health 200"

if [ -f "$work/Caddyfile" ]; then
  if [ ! -f /etc/caddy/Caddyfile ] || ! cmp -s "$work/Caddyfile" /etc/caddy/Caddyfile; then
    if [ -f /etc/caddy/Caddyfile ]; then
      cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.old
      had_old_caddy=1
    fi
    install -m 0644 "$work/Caddyfile" "/etc/caddy/Caddyfile.new.$$"
    mv -f "/etc/caddy/Caddyfile.new.$$" /etc/caddy/Caddyfile
    swapped_caddy=1
    if systemctl reload caddy; then
      echo "caddy config updated"
    else
      echo "PROBLEM: caddy reload failed; rolling back entire deploy"
      rollback_all
      exit 1
    fi
  fi
fi

# =====================================================================
# PHASE 3: Atomic site swap, safe pruning, and SSH hardening.
# =====================================================================
mkdir -p /srv/site-releases
rel="/srv/site-releases/${commit}-$(date +%s)-$$"
rm -rf "$rel"
mkdir -p "$rel"
cp -R "$site_src/." "$rel/"
chmod -R a+rX "$rel"
if [ -d /srv/site ] && [ ! -L /srv/site ]; then
  rm -rf /srv/site.pre-symlink
  mv /srv/site /srv/site.pre-symlink
  ln -s "$rel" /srv/site
  rm -rf /srv/site.pre-symlink
else
  ln -sfn "$rel" "/srv/site.next.$$"
  mv -Tf "/srv/site.next.$$" /srv/site
fi

# Prune old site releases beyond the 3 newest, NEVER deleting the active /srv/site target (clock-skew safe).
active=$(readlink -f /srv/site 2>/dev/null || echo "$rel")
python3 - /srv/site-releases "$active" "$rel" <<'PY'
import os, shutil, sys
base, active, current = sys.argv[1:4]
keep = {os.path.realpath(active), os.path.realpath(current)}
entries = []
for name in os.listdir(base):
    full = os.path.join(base, name)
    if os.path.isdir(full):
        entries.append((os.path.getmtime(full), full))
entries.sort(reverse=True)
for _, full in entries[3:]:
    if os.path.realpath(full) not in keep:
        shutil.rmtree(full, ignore_errors=True)
PY
echo "site updated: $(ls /srv/site | wc -l) entries"

# SSH: no password logins, and the port closed (the Hetzner console still works).
if ufw status | grep -Eq '^22/tcp[[:space:]].*ALLOW'; then
  ufw delete allow 22/tcp >/dev/null
  echo "ssh port closed"
fi
mkdir -p /etc/ssh/sshd_config.d
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > "$work/10-nasphotos.conf"
if [ ! -f /etc/ssh/sshd_config.d/10-nasphotos.conf ] || ! cmp -s "$work/10-nasphotos.conf" /etc/ssh/sshd_config.d/10-nasphotos.conf; then
  install -m 0644 "$work/10-nasphotos.conf" "/etc/ssh/sshd_config.d/10-nasphotos.conf.new.$$"
  mv -f "/etc/ssh/sshd_config.d/10-nasphotos.conf.new.$$" /etc/ssh/sshd_config.d/10-nasphotos.conf
  if sshd -t; then
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
  else
    echo "WARNING: sshd -t failed after writing 10-nasphotos.conf; not reloading sshd" >&2
  fi
fi
echo "installed commit $commit"
