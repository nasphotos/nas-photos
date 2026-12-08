#!/bin/sh
# Brings the nasphotos.app server up to date with this repository: the upload relay
# (relay/relay.py) and the website (site/). Run as root on the server, with the commit to
# install and the SHA-256 of that commit's relay.py, both given with the command:
#
#   sh update.sh COMMIT RELAY_SHA256
#
# Nothing is taken from whatever happens to be on main: the commit is fetched by its id and
# the relay must match the checksum, or nothing changes. Keeps the previous relay as
# relay.py.old. Also closes SSH (port 22): the server is looked after from the Hetzner
# console, and the relay sees every connect code. To open it again: ufw allow 22/tcp
set -eu
commit=${1:?give the commit to install}
want=${2:?give the SHA-256 of relay.py}
case "$commit" in *[!0-9a-f]*|"") echo "not a commit id"; exit 1;; esac
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -fsSL -o "$work/repo.tgz" "https://codeload.github.com/nasphotos/nas-photos/tar.gz/$commit"
mkdir "$work/src"
tar xzf "$work/repo.tgz" -C "$work/src" --strip-components 1
src="$work/src"
echo "$want  $src/relay/relay.py" | sha256sum -c - || { echo "relay.py does not match: nothing changed"; exit 1; }

# The link program the relay dials each NAS with. (The server's first set-up asked tar for
# "dumbpipe" where the archive holds "./dumbpipe", so it was never installed and every upload
# was dropped; found 6 Dec 2026.) Installed here when missing, checked against its checksum.
if ! /usr/local/bin/dumbpipe --version >/dev/null 2>&1; then
  curl -fsSL -o "$work/dumbpipe.tgz" https://github.com/n0-computer/dumbpipe/releases/download/v0.40.2/dumbpipe-v0.40.2-linux-x86_64.tar.gz
  echo "25823c4fb7d10430740a1b57111108c6950c2eb901874a7ebd894bda5894089d  $work/dumbpipe.tgz" | sha256sum -c -
  mkdir "$work/dumbpipe"
  tar xzf "$work/dumbpipe.tgz" -C "$work/dumbpipe"
  install -m 0755 "$work/dumbpipe/dumbpipe" /usr/local/bin/dumbpipe
  echo "link program installed"
fi
echo "link program: $(/usr/local/bin/dumbpipe --version)"

python3 -m py_compile "$src/relay/relay.py"
if ! cmp -s "$src/relay/relay.py" /opt/nasphotos-relay/relay.py; then
  cp /opt/nasphotos-relay/relay.py /opt/nasphotos-relay/relay.py.old
  install -m 0755 "$src/relay/relay.py" /opt/nasphotos-relay/relay.py
  systemctl restart nasphotos-relay
  echo "relay updated and restarted"
else
  echo "relay already current"
fi

mkdir -p /srv/site.new
cp -R "$src/site/." /srv/site.new/
rm -rf /srv/site.old
[ -d /srv/site ] && mv /srv/site /srv/site.old
mv /srv/site.new /srv/site
echo "site updated: $(ls /srv/site | wc -l) entries"

sleep 2
curl -fsS -o /dev/null -w "relay health %{http_code}\n" http://127.0.0.1:8080/health
# The relay must be able to start the link program as its own user.
if runuser -u relay -- /usr/local/bin/dumbpipe --version >/dev/null 2>&1; then echo "relay can run the link program"; else echo "PROBLEM: the relay user cannot run the link program"; fi

# SSH: no password logins, and the port closed (the Hetzner console still works).
if ufw status | grep -q "^22/tcp"; then
  ufw delete allow 22/tcp >/dev/null
  echo "ssh port closed"
fi
mkdir -p /etc/ssh/sshd_config.d
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/10-nasphotos.conf
systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
echo "installed commit $commit"
