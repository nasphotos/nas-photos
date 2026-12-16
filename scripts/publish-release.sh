#!/bin/sh
# Makes a release of this repository: a tag signed with the release key, which the server
# deploys once the checks workflow has passed on it (server/deploy.sh). Run on the
# maintainer's Mac, in a clone of nasphotos/nas-photos with push access.
#
#   scripts/publish-release.sh init           once: make the release key, write server/allowed-signers
#   scripts/publish-release.sh v1.2.3         show what will be released, ask, then sign and push the tag
#   scripts/publish-release.sh v1.2.3 --yes   the same without asking
#
# The key has no passphrase so a release can be made unattended; it never leaves this Mac
# (~/.ssh, readable only by its owner). Anyone with this Mac's account can also push to the
# repository, so a passphrase would add little.
set -eu
KEY="$HOME/.ssh/nasphotos-release"
cd "$(dirname "$0")/.."
signing() { git -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen "$@"; }

case "${1:-}" in
  init)
    if [ ! -f "$KEY" ]; then
      mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
      ssh-keygen -q -t ed25519 -N "" -C "release@nasphotos.app" -f "$KEY"
    fi
    printf 'release@nasphotos.app namespaces="git" %s\n' "$(cut -d' ' -f1,2 "$KEY.pub")" > server/allowed-signers
    echo "wrote server/allowed-signers; commit and push it with the workflows. For setup-deploy.sh:"
    echo "  SIGNERS_SHA256 $(shasum -a 256 server/allowed-signers | cut -d' ' -f1)"
    exit 0
    ;;
esac

tag=${1:-}
case "$tag" in *"
"*) tag="" ;; esac
printf '%s\n' "$tag" | grep -Eqx 'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)' \
  || { echo "usage: scripts/publish-release.sh init | v1.2.3 [--yes]"; exit 1; }
yes=${2:-}

[ -f "$KEY" ] || { echo "no release key; run scripts/publish-release.sh init first"; exit 1; }
[ "$(git rev-parse --abbrev-ref HEAD)" = main ] || { echo "not on main"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "uncommitted changes"; exit 1; }
git fetch -q origin main --tags
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || { echo "main differs from origin/main; push or pull first"; exit 1; }
if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then echo "$tag exists already"; exit 1; fi

last=$(git tag -l 'v*' --sort=-v:refname | head -n 1)
if [ -n "$last" ] && [ "$(printf '%s\n%s\n' "$tag" "$last" | sort -V | tail -n 1)" != "$tag" ]; then
  echo "$tag is not newer than $last; the server only installs newer releases"; exit 1
fi
echo "Releasing $tag at $(git log -1 --format='%h %s')"
if [ -n "$last" ]; then
  echo "Changes since $last:"; git log --oneline "$last..HEAD"; git diff --stat "$last" HEAD | tail -n 1
fi
if [ "$yes" != --yes ]; then
  printf 'Sign and push %s? [y/N] ' "$tag"; read -r answer
  [ "$answer" = y ] || { echo "nothing done"; exit 1; }
fi

# The signature must verify against the committed signers file, as it will on the server.
signing -c user.signingkey="$KEY" tag -s "$tag" -m "$tag"
if ! signing -c gpg.ssh.allowedSignersFile=server/allowed-signers verify-tag "$tag" >/dev/null 2>&1; then
  git tag -d "$tag" >/dev/null
  echo "the tag's signature does not match server/allowed-signers; nothing pushed"
  exit 1
fi
git push -q origin "refs/tags/$tag"
echo "pushed $tag: it becomes a release once the checks pass, and the server installs it within ~5 minutes"
echo "(https://nasphotos.app/deploy.json shows the result)"
