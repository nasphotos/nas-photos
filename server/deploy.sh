#!/bin/sh
# Deploys the newest release of this repository to the nasphotos.app server. Run every five
# minutes by nasphotos-deploy.timer (installed by setup-deploy.sh). A release is deployed only if:
#   - its tag is a version (v1.2.3) newer than what runs, and newer than any rolled-back version;
#   - the tag is an annotated tag named the same inside, signed by the release key in
#     /etc/nasphotos/allowed-signers (so a stolen GitHub account alone cannot deploy anything);
#   - the checks workflow (.github/workflows/checks.yml) passed on exactly the tag's commit.
# The install is that signed commit's update.sh, run on the verified files (nothing is downloaded
# again); it keeps the previous relay and rolls it back if /health fails.
#
#   nasphotos-deploy                    what the timer runs
#   nasphotos-deploy --rollback v1.2.3  go back to v1.2.3 and hold: releases up to the one rolled
#                                       back from are skipped until a newer one is published
#   nasphotos-deploy --retry            try again the releases given up on after three failures
#
# The journal has every step; the last result is at https://nasphotos.app/deploy.json.
set -eu

REPO="nasphotos/nas-photos"
# Overridable only for tests; the timer runs it with none of these set.
STATE=${NASPHOTOS_STATE:-/var/lib/nasphotos}
SIGNERS=${NASPHOTOS_SIGNERS:-/etc/nasphotos/allowed-signers}
API=${NASPHOTOS_API:-"https://api.github.com/repos/$REPO"}
GIT_URL=${NASPHOTOS_GIT:-"https://github.com/$REPO.git"}
SBIN=${NASPHOTOS_SBIN:-/usr/local/sbin}
UNITS=${NASPHOTOS_UNITS:-/etc/systemd/system}

MAX_TRIES=3

mode=auto
case "${1:-}" in
  --rollback) mode=rollback; want=${2:?give the release tag to go back to} ;;
  --retry) mode=retry ;;
  "") ;;
  *) echo "usage: nasphotos-deploy [--rollback v1.2.3 | --retry]"; exit 2 ;;
esac

mkdir -p "$STATE/public"
chmod 0755 "$STATE" "$STATE/public"
exec 9>"$STATE/deploy.lock"
if [ "$mode" = auto ]; then
  flock -n 9 || { echo "another deploy is running"; exit 0; }
else
  flock -w 900 9 || { echo "another deploy is still running after 15 minutes"; exit 1; }
fi

work=$(mktemp -d)
trap 'rm -rf "$work"; publish || true' EXIT
trap 'exit 1' INT TERM

is_version() {
  case "$1" in *"
"*) return 1 ;; esac
  printf '%s\n' "$1" | grep -Eqx 'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'; }
# newer A B: version A is strictly newer than B ("none" is older than everything).
newer() {
  [ "$2" = none ] && return 0
  [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]
}
read_state() { cat "$STATE/$1" 2>/dev/null || echo "${2-none}"; }

# /deploy.json (served from $STATE/public, so a site swap keeps it) says what runs, what the last
# attempt did, any rollback hold, and when the server last looked (a heartbeat for the watch).
clean() { printf '%s' "$1" | tr -d '"\\' | tr -c '[:print:]' ' '; }
record() { # tag commit result message: the last deploy attempt
  printf '%s\n' "$(clean "$1")" "$(clean "$2")" "$(clean "$3")" "$(clean "$4")" \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$STATE/last"
}
publish() {
  { read -r l_tag; read -r l_commit; read -r l_result; read -r l_msg; read -r l_at; } < "$STATE/last" 2>/dev/null \
    || { l_tag=""; l_commit=""; l_result=""; l_msg=""; l_at=""; }
  printf '{"deployed":"%s","hold":"%s","tag":"%s","commit":"%s","result":"%s","message":"%s","at":"%s","checked":"%s"}\n' \
    "$(clean "$(read_state deployed '')")" "$(clean "$(read_state hold '')")" \
    "$(clean "$l_tag")" "$(clean "$l_commit")" "$(clean "$l_result")" "$(clean "$l_msg")" "$(clean "$l_at")" \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$STATE/public/deploy.json.new"
  chmod 0644 "$STATE/public/deploy.json.new"
  mv -f "$STATE/public/deploy.json.new" "$STATE/public/deploy.json"
}

# A passing problem (network, GitHub, checks still running): try again next time, record nothing.
later() { echo "not now: $1"; [ "$mode" = auto ] || exit 1; exit 0; }
# A real problem with this release: record it; give up after $MAX_TRIES.
fail() {
  echo "PROBLEM: $1"
  if [ "$(read_state failed-tag '')" = "$tag" ]; then
    tries=$(( $(read_state failed-tries 0) + 1 ))
  else
    tries=1
  fi
  echo "$tag" > "$STATE/failed-tag"; echo "$tries" > "$STATE/failed-tries"
  # Given up on after $MAX_TRIES: skipped from now on, so the releases below it still deploy.
  if [ "$tries" -ge "$MAX_TRIES" ] && ! grep -qx "$tag" "$STATE/given-up" 2>/dev/null; then
    echo "$tag" >> "$STATE/given-up"
  fi
  record "$tag" "${commit:-}" failed "$1 (attempt $tries of $MAX_TRIES)"
  exit 1
}

current=$(read_state deployed)
hold=$(read_state hold)

if [ "$mode" = rollback ]; then
  tag=$want
  is_version "$tag" || { echo "$tag is not like v1.2.3"; exit 2; }
else
  # Releases, newest first by version, not by date: a fix to an older line must not win.
  code=$(curl -sS -o "$work/releases.json" -w '%{http_code}' --max-time 60 \
    -H "Accept: application/vnd.github+json" "$API/releases?per_page=50" || echo 000)
  [ "$code" = 200 ] || later "GitHub answered $code"
  # --retry forgets the releases given up on, so each gets $MAX_TRIES more tries.
  if [ "$mode" = retry ]; then rm -f "$STATE/given-up" "$STATE/failed-tag" "$STATE/failed-tries"; fi
  tag=$(python3 - "$work/releases.json" "$STATE/given-up" <<'PY' || true
import json, re, sys
try:
    rel = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(1)
pat = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
tags = [r.get("tag_name", "") for r in rel if isinstance(r, dict)
        and not r.get("draft") and not r.get("prerelease")]
try:
    given_up = set(open(sys.argv[2]).read().split())
except OSError:
    given_up = set()
tags = [t for t in tags if pat.fullmatch(t) and t not in given_up]
if tags:
    print(max(tags, key=lambda t: tuple(int(x) for x in t[1:].split("."))))
PY
)
  [ -n "$tag" ] || { echo "no release yet"; exit 0; }
  newer "$tag" "$current" || exit 0
  if [ "$hold" != none ] && ! newer "$tag" "$hold"; then
    echo "holding: $tag is not newer than rolled-back $hold"; exit 0
  fi
fi

# Fetch exactly the tag (a branch of the same name cannot stand in for it).
git init -q "$work/src"
cd "$work/src"
git fetch -q --depth 1 "$GIT_URL" "+refs/tags/$tag:refs/tags/$tag" || later "could not fetch $tag"
[ "$(git cat-file -t "refs/tags/$tag")" = tag ] || fail "$tag is not an annotated, signed tag"
[ "$(git cat-file tag "refs/tags/$tag" | sed -n 's/^tag //p' | head -n 1)" = "$tag" ] \
  || fail "the tag object pushed as $tag carries another name"
git -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen -c gpg.ssh.allowedSignersFile="$SIGNERS" \
  verify-tag "$tag" >/dev/null 2>&1 || fail "$tag is not signed by the release key"
commit=$(git rev-parse "refs/tags/$tag^{commit}")
git -c advice.detachedHead=false checkout -q "$commit"

# The checks workflow must have passed on exactly this commit. GitHub deletes workflow runs after
# 90 days, so a release this server deployed before (recorded in $STATE/history) is trusted to have
# passed then; that keeps --rollback working to any release that once ran here.
if grep -qx "$tag $commit" "$STATE/history" 2>/dev/null; then
  ok=yes; echo "$tag ($commit) passed its checks when first deployed here"
else
code=$(curl -sS -o "$work/runs.json" -w '%{http_code}' --max-time 60 \
  -H "Accept: application/vnd.github+json" "$API/actions/workflows/checks.yml/runs?head_sha=$commit&event=push&per_page=50" || echo 000)
[ "$code" = 200 ] || later "GitHub answered $code for the checks of $commit"
ok=$(python3 - "$work/runs.json" "$commit" "$tag" <<'PY'
import json, sys
try:
    runs = json.load(open(sys.argv[1])).get("workflow_runs", [])
except Exception:
    print("unknown"); sys.exit()
# Only the run the tag push started tests this commit's own workflow (a pull request run tests a merge).
# The endpoint already lists only checks.yml's push runs; the path check is belt and braces and
# accepts GitHub's documented "<path>@<ref>" form as well as the bare path.
P = ".github/workflows/checks.yml"
mine = [r for r in runs if (str(r.get("path", "")) == P or str(r.get("path", "")).startswith(P + "@"))
        and r.get("head_sha") == sys.argv[2] and r.get("event") == "push" and r.get("head_branch") == sys.argv[3]]
if any(r.get("conclusion") == "success" for r in mine):
    print("yes")
elif not mine:
    print("none")
elif any(r.get("status") != "completed" for r in mine):
    print("pending")
else:
    print("no")
PY
)
fi
case "$ok" in
  yes) ;;
  none) later "no checks run found for $commit: still starting, or older than GitHub keeps runs (90 days); publish a new patch release to deploy it" ;;
  pending|unknown) later "checks on $commit have not finished" ;;
  *) fail "checks failed on $commit" ;;
esac

relay_sha=$(sha256sum relay/relay.py | cut -d' ' -f1)
echo "deploying $tag ($commit)"
if env UPDATE_SRC="$work/src" sh server/update.sh "$commit" "$relay_sha"; then
  echo "$tag" > "$STATE/deployed"
  grep -qx "$tag $commit" "$STATE/history" 2>/dev/null || echo "$tag $commit" >> "$STATE/history"
  rm -f "$STATE/failed-tag" "$STATE/failed-tries"
  if [ "$mode" = rollback ]; then
    # Hold back everything up to the highest release rolled back from, across several rollbacks.
    newhold=$hold
    if [ "$current" != none ] && newer "$current" "$newhold"; then newhold=$current; fi
    if [ "$newhold" != none ] && newer "$newhold" "$tag"; then echo "$newhold" > "$STATE/hold"; fi
  else
    if [ "$hold" != none ] && newer "$tag" "$hold"; then rm -f "$STATE/hold"; fi
    # Keep this script and its timer current from the same signed commit; never on a rollback,
    # which would bring back older deploy logic. The release key is never replaced this way:
    # changing it takes setup-deploy.sh, by hand.
    if [ -f server/deploy.sh ] && sh -n server/deploy.sh; then
      install -m 0755 server/deploy.sh "$SBIN/nasphotos-deploy.new"
      mv -f "$SBIN/nasphotos-deploy.new" "$SBIN/nasphotos-deploy"
    fi
    for u in nasphotos-deploy.service nasphotos-deploy.timer; do
      if [ -f "server/$u" ] && ! cmp -s "server/$u" "$UNITS/$u"; then
        install -m 0644 "server/$u" "$UNITS/$u"
        systemctl daemon-reload
      fi
    done
  fi
  record "$tag" "$commit" ok "deployed"
  echo "deployed $tag"
else
  fail "update.sh failed for $tag (it rolls the relay back on a failed health check)"
fi
