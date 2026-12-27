#!/bin/sh
# One-time setup (and live key-rotation) of automatic deploys on the nasphotos.app server.
# Run as root from the Hetzner console, with the full commit to install from and the SHA-256 of
# that commit's server/allowed-signers (lowercase hex only, so the console's lost Shift key doesn't matter):
#
#   curl -fsSL --proto-default https -o /root/setup-deploy.sh raw.githubusercontent.com/nasphotos/nas-photos/COMMIT/server/setup-deploy.sh
#   sh /root/setup-deploy.sh COMMIT SIGNERS-SHA256
#
# Installs server/deploy.sh as /usr/local/sbin/nasphotos-deploy, the release key as
# /etc/nasphotos/allowed-signers, and a timer that runs the deploy every five minutes.
set -eu
commit=${1:?give the commit to install from}
want=${2:?give the SHA-256 of server/allowed-signers}

hex() { case "$1" in *[!0-9a-f]*|"") return 1 ;; esac; [ "${#1}" -eq "$2" ]; }
hex "$commit" 40 || { echo "commit must be 40 lowercase hex characters"; exit 1; }
hex "$want" 64 || { echo "SHA-256 must be 64 lowercase hex characters"; exit 1; }

command -v git >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq git; }
command -v flock >/dev/null 2>&1 || { echo "flock is missing (util-linux)"; exit 1; }

install -d -m 0755 /etc/nasphotos /var/lib/nasphotos /var/lib/nasphotos/public
# Hold deploy.lock so key rotation or script replacement never races a running timer deploy.
exec 9>/var/lib/nasphotos/deploy.lock
flock -w 900 9 || { echo "an automatic deploy is still running"; exit 1; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
trap 'exit 1' INT TERM
curl -fsSL --connect-timeout 15 --max-time 60 -o "$work/repo.tgz" \
  "https://codeload.github.com/nasphotos/nas-photos/tar.gz/$commit"
mkdir "$work/src"
tar xzf "$work/repo.tgz" -C "$work/src" --strip-components 1
src="$work/src/server"

printf '%s  %s\n' "$want" "$src/allowed-signers" | sha256sum -c - >/dev/null \
  || { echo "allowed-signers does not match: nothing changed"; exit 1; }
sh -n "$src/deploy.sh"

install -m 0644 "$src/allowed-signers" "/etc/nasphotos/allowed-signers.new.$$"
mv -f "/etc/nasphotos/allowed-signers.new.$$" /etc/nasphotos/allowed-signers
install -m 0755 "$src/deploy.sh" "/usr/local/sbin/nasphotos-deploy.new.$$"
mv -f "/usr/local/sbin/nasphotos-deploy.new.$$" /usr/local/sbin/nasphotos-deploy
install -m 0644 "$src/nasphotos-deploy.service" "/etc/systemd/system/nasphotos-deploy.service.new.$$"
mv -f "/etc/systemd/system/nasphotos-deploy.service.new.$$" /etc/systemd/system/nasphotos-deploy.service
install -m 0644 "$src/nasphotos-deploy.timer" "/etc/systemd/system/nasphotos-deploy.timer.new.$$"
mv -f "/etc/systemd/system/nasphotos-deploy.timer.new.$$" /etc/systemd/system/nasphotos-deploy.timer
systemctl daemon-reload
systemctl enable --now nasphotos-deploy.timer
# Release lock before triggering the first deploy service run.
exec 9>&-
echo "automatic deploys are on; first check now:"
systemctl start nasphotos-deploy.service || true
journalctl -u nasphotos-deploy.service -n 20 --no-pager || true
