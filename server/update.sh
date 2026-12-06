#!/bin/sh
# Brings the nasphotos.app server up to date with this repository: the upload relay
# (relay/relay.py) and the website (site/). Run as root on the server:
#
#   curl -fsSL -o /root/update.sh https://raw.githubusercontent.com/nasphotos/nas-photos/main/server/update.sh && sh /root/update.sh
#
# It changes nothing else, and keeps the previous relay as relay.py.old.
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -fsSL -o "$work/repo.tgz" https://codeload.github.com/nasphotos/nas-photos/tar.gz/refs/heads/main
tar xzf "$work/repo.tgz" -C "$work"
src="$work/nas-photos-main"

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
