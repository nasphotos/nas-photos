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
