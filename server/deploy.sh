#!/bin/sh
# Deploys the newest release to the nasphotos.app server. Run every five minutes by
# nasphotos-deploy.timer (installed by setup-deploy.sh). It looks in myobligatoryllc/nas-photos,
# and only if that has nothing newer (or doesn't answer) in the older nasphotos/nas-photos: the way
# back if the first can't be used. The rules are the same for both. A release is deployed only if:
#   - its tag is a version (v1.2.3) newer than what runs, and newer than any rolled-back version;
#   - it has a published (non-draft, non-prerelease) GitHub release;
#   - the tag is an annotated tag named the same inside, signed by the release key in
#     /etc/nasphotos/allowed-signers (so a stolen GitHub account alone cannot deploy anything);
#   - the checks workflow (.github/workflows/checks.yml) passed on exactly the tag's commit.
# The install is that signed commit's update.sh, run on the verified files (nothing is downloaded
# again); it keeps previous versions and rolls back atomically if health or reload checks fail.
#
#   nasphotos-deploy                    what the timer runs
#   nasphotos-deploy --rollback v1.2.3  go back to v1.2.3 and hold: releases up to the one rolled
#                                       back from are skipped until a newer one is published
#   nasphotos-deploy --retry            try again the releases given up on after three failures
#
# The journal has every step; the last result is at https://nasphotos.app/deploy.json.
set -eu

# Overridable only for tests; the timer runs it with none of these set.
STATE=${NASPHOTOS_STATE:-/var/lib/nasphotos}
SIGNERS=${NASPHOTOS_SIGNERS:-/etc/nasphotos/allowed-signers}
# Each source: name, its GitHub API, its git address.
if [ -n "${NASPHOTOS_SOURCES:-}" ]; then
  SOURCES=$NASPHOTOS_SOURCES
else
  SOURCES=$(for r in myobligatoryllc/nas-photos nasphotos/nas-photos; do
    echo "$r https://api.github.com/repos/$r https://github.com/$r.git"; done)
fi
SOURCE_COUNT=$(printf '%s\n' "$SOURCES" | wc -l)
export GIT_TERMINAL_PROMPT=0
SBIN=${NASPHOTOS_SBIN:-/usr/local/sbin}
UNITS=${NASPHOTOS_UNITS:-/etc/systemd/system}

MAX_TRIES=3
MAX_RELEASE_PROBES=5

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

write_atomic() {
  f="$1"; val="$2"
  printf '%s\n' "$val" > "$f.new.$$"
  mv -f "$f.new.$$" "$f"
}

is_version() {
  case "$1" in *"
"*) return 1 ;; esac
  printf '%s\n' "$1" | grep -Eqx 'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
}

# newer A B: version A is strictly newer than B ("none" is older than everything).
newer() {
  [ "$2" = none ] && return 0
  [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]
}

read_state() { cat "$STATE/$1" 2>/dev/null || echo "${2-none}"; }

record() { # tag commit result message: the last deploy attempt
  python3 - "$STATE/last" "$1" "$2" "$3" "$4" <<'PY'
import datetime as dt, json, os, sys
path, tag, commit, result, msg = sys.argv[1:6]
obj = {
    "tag": tag, "commit": commit, "result": result, "message": msg,
    "at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
tmp = f"{path}.new.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(obj, f)
os.replace(tmp, path)
PY
}

# /deploy.json (served from $STATE/public, so a site swap keeps it) says what runs, what the last
# attempt did, any rollback hold, and when the server last looked (a heartbeat for the watch).
publish() {
  python3 - "$STATE" <<'PY'
import datetime as dt, json, os, sys
state = sys.argv[1]
def rd(name):
    try:
        return open(os.path.join(state, name), encoding="utf-8").read().strip()
    except OSError:
        return ""
last = {}
last_path = os.path.join(state, "last")
if os.path.exists(last_path):
    raw = open(last_path, encoding="utf-8", errors="replace").read()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            last = parsed
    except Exception:
        lines = raw.splitlines()
        keys = ("tag", "commit", "result", "message", "at")
        last = {k: (lines[i] if i < len(lines) else "") for i, k in enumerate(keys)}
out = {
    "deployed": rd("deployed"),
    "hold": rd("hold"),
    "tag": str(last.get("tag", "")),
    "commit": str(last.get("commit", "")),
    "result": str(last.get("result", "")),
    "message": str(last.get("message", "")),
    "at": str(last.get("at", "")),
    "checked": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
dest = os.path.join(state, "public", "deploy.json")
tmp = f"{dest}.new.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(out, f)
    f.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, dest)
PY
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
  write_atomic "$STATE/failed-tag" "$tag"
  write_atomic "$STATE/failed-tries" "$tries"
  # Given up on after $MAX_TRIES: skipped from now on, so the releases below it still deploy.
  if [ "$tries" -ge "$MAX_TRIES" ] && ! grep -Fqx -- "$tag" "$STATE/given-up" 2>/dev/null; then
    { cat "$STATE/given-up" 2>/dev/null || true; printf '%s\n' "$tag"; } > "$STATE/given-up.new.$$"
    mv -f "$STATE/given-up.new.$$" "$STATE/given-up"
  fi
  record "$tag" "${commit:-}" failed "$1 (attempt $tries of $MAX_TRIES)"
  exit 1
}

use_source() { # 1, 2...: sets REPO, API and GIT_URL
  line=$(printf '%s\n' "$SOURCES" | sed -n "${1}p")
  REPO=${line%% *}; GIT_URL=${line##* }; API=${line#* }; API=${API%% *}
}

current=$(read_state deployed)
hold=$(read_state hold)

# The newest published release of the source in use, newer than what runs or is held: into $tag,
# left empty if there is none. What kept it from looking goes into $trouble, and the next source is
# asked. Call it on a line of its own: after "if" or "||" the shell would ignore errors inside.
pick_release() {
  # Discover vX.Y.Z tags via git ls-remote (0 REST API calls on idle polls, and completely
  # immune to companion-* releases filling up /releases?per_page=50).
  git ls-remote --tags "$GIT_URL" 'refs/tags/v*' > "$work/tags.txt" 2>/dev/null \
    || { trouble="could not list tags from $GIT_URL"; return 0; }

  candidates=$(python3 - "$work/tags.txt" "$STATE/given-up" "$current" "$hold" "$MAX_RELEASE_PROBES" <<'PY'
import re, sys
pat = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
ver = lambda t: tuple(int(x) for x in t[1:].split("."))
try:
    given_up = set(open(sys.argv[2], encoding="utf-8").read().split())
except OSError:
    given_up = set()
cur, hold, cap = sys.argv[3], sys.argv[4], int(sys.argv[5])
floor = None
for s in (cur, hold):
    if pat.fullmatch(s):
        v = ver(s)
        if floor is None or v > floor:
            floor = v
seen = set()
for line in open(sys.argv[1], encoding="utf-8"):
    parts = line.strip().split("\t")
    if len(parts) != 2:
        continue
    ref = parts[1]
    if ref.endswith("^{}"):
        ref = ref[:-3]
    if not ref.startswith("refs/tags/"):
        continue
    t = ref[len("refs/tags/"):]
    if not pat.fullmatch(t) or t in given_up:
        continue
    if floor is not None and ver(t) <= floor:
        continue
    seen.add(t)
for t in sorted(seen, key=ver, reverse=True)[:cap]:
    print(t)
PY
  )

  if [ -n "$candidates" ]; then
    # Query published releases first so pushing >MAX_RELEASE_PROBES unreleased higher v* tags cannot starve a real release.
    page=1
    while [ "$page" -le 5 ] && [ -z "$tag" ]; do
      code=$(curl -sS -o "$work/rels.json" -w '%{http_code}' --connect-timeout 15 --max-time 60 \
        -H "Accept: application/vnd.github+json" "$API/releases?per_page=100&page=$page" || echo 000)
      if [ "$code" != 200 ]; then
        break
      fi
      pick=$(python3 - "$work/rels.json" "$work/tags.txt" "$STATE/given-up" "$current" "$hold" <<'PY'
import json, re, sys
pat = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
ver = lambda t: tuple(int(x) for x in t[1:].split("."))
try:
    rels = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("ERR"); sys.exit()
if not isinstance(rels, list):
    print("ERR"); sys.exit()
try:
    given_up = set(open(sys.argv[3], encoding="utf-8").read().split())
except OSError:
    given_up = set()
remote = set()
for line in open(sys.argv[2], encoding="utf-8"):
    parts = line.strip().split("\t")
    if len(parts) == 2 and parts[1].startswith("refs/tags/"):
        t = parts[1][len("refs/tags/"):]
        if t.endswith("^{}"): t = t[:-3]
        remote.add(t)
cur, hold = sys.argv[4], sys.argv[5]
floor = None
for s in (cur, hold):
    if pat.fullmatch(s):
        v = ver(s)
        if floor is None or v > floor:
            floor = v
best = None
for r in rels:
    if not isinstance(r, dict) or r.get("draft") or r.get("prerelease"):
        continue
    t = r.get("tag_name")
    if not isinstance(t, str) or not pat.fullmatch(t) or t in given_up or t not in remote:
        continue
    if floor is not None and ver(t) <= floor:
        continue
    if best is None or ver(t) > ver(best):
        best = t
if best:
    print("TAG:" + best)
elif len(rels) < 100:
    print("DONE")
else:
    print("MORE")
PY
      )
      case "$pick" in
        TAG:*) tag="${pick#TAG:}" ;;
        DONE|ERR) break ;;
        MORE) page=$((page + 1)) ;;
      esac
    done

    # Fallback: probe the top MAX_RELEASE_PROBES newest v* tags directly (in case >500 companion-* releases precede v*).
    if [ -z "$tag" ]; then
      for cand in $candidates; do
        code=$(curl -sS -o "$work/rel.json" -w '%{http_code}' --connect-timeout 15 --max-time 60 \
          -H "Accept: application/vnd.github+json" "$API/releases/tags/$cand" || echo 000)
        if [ "$code" = 404 ]; then
          continue
        fi
        [ "$code" = 200 ] || { trouble="GitHub answered $code for release $cand of $REPO"; return 0; }
        published=$(python3 - "$work/rel.json" "$cand" <<'PY'
import json, sys
try:
    r = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("no"); sys.exit()
if isinstance(r, dict) and r.get("tag_name") == sys.argv[2] and not r.get("draft") and not r.get("prerelease"):
    print("yes")
else:
    print("no")
PY
        )
        if [ "$published" = yes ]; then
          tag=$cand
          break
        fi
      done
    fi
  fi
  return 0
}

if [ "$mode" = rollback ]; then
  tag=$want
  is_version "$tag" || { echo "$tag is not like v1.2.3"; exit 2; }
else
  # --retry forgets the releases given up on, so each gets $MAX_TRIES more tries.
  if [ "$mode" = retry ]; then rm -f "$STATE/given-up" "$STATE/failed-tag" "$STATE/failed-tries"; fi

  i=1; tag=""; trouble=""
  while [ "$i" -le "$SOURCE_COUNT" ] && [ -z "$tag" ]; do
    use_source "$i"; i=$((i + 1))
    pick_release
  done
  [ -n "$tag" ] || [ -z "$trouble" ] || later "$trouble"
  [ -n "$tag" ] || { echo "no newer release"; exit 0; }
  newer "$tag" "$current" || exit 0
  if [ "$hold" != none ] && ! newer "$tag" "$hold"; then
    echo "holding: $tag is not newer than rolled-back $hold"; exit 0
  fi
fi

# Fetch exactly the tag (a branch of the same name cannot stand in for it).
git init -q "$work/src"
cd "$work/src"
fetch_tag() { git fetch -q --depth 1 "$GIT_URL" "+refs/tags/$tag:refs/tags/$tag"; }
if [ "$mode" = rollback ]; then
  # Older releases are only in the older repository.
  i=1; got=no
  while [ "$i" -le "$SOURCE_COUNT" ] && [ "$got" = no ]; do
    use_source "$i"; i=$((i + 1))
    if fetch_tag 2>/dev/null; then got=yes; fi
  done
  [ "$got" = yes ] || later "could not fetch $tag"
else
  fetch_tag || later "could not fetch $tag from $REPO"
fi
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
if grep -Fqx -- "$tag $commit" "$STATE/history" 2>/dev/null; then
  ok=yes; echo "$tag ($commit) passed its checks when first deployed here"
else
  code=$(curl -sS -o "$work/runs.json" -w '%{http_code}' --connect-timeout 15 --max-time 60 \
    -H "Accept: application/vnd.github+json" "$API/actions/workflows/checks.yml/runs?head_sha=$commit&event=push&per_page=50" || echo 000)
  [ "$code" = 200 ] || later "GitHub answered $code for the checks of $commit"
  ok=$(python3 - "$work/runs.json" "$commit" "$tag" <<'PY'
import json, sys
try:
    runs = json.load(open(sys.argv[1], encoding="utf-8")).get("workflow_runs", [])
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
echo "deploying $tag ($commit) from $REPO"
if env UPDATE_SRC="$work/src" sh server/update.sh "$commit" "$relay_sha"; then
  # Record deployed + history + last together before optional self-update so deploy.json stays coherent.
  write_atomic "$STATE/deployed" "$tag"
  if ! grep -Fqx -- "$tag $commit" "$STATE/history" 2>/dev/null; then
    { cat "$STATE/history" 2>/dev/null || true; printf '%s %s\n' "$tag" "$commit"; } > "$STATE/history.new.$$"
    mv -f "$STATE/history.new.$$" "$STATE/history"
  fi
  rm -f "$STATE/failed-tag" "$STATE/failed-tries"
  if [ "$mode" = rollback ]; then
    # Hold back everything up to the highest release rolled back from, across several rollbacks.
    newhold=$hold
    if [ "$current" != none ] && newer "$current" "$newhold"; then newhold=$current; fi
    if [ "$newhold" != none ] && newer "$newhold" "$tag"; then write_atomic "$STATE/hold" "$newhold"; fi
  else
    if [ "$hold" != none ] && newer "$tag" "$hold"; then rm -f "$STATE/hold"; fi
  fi
  record "$tag" "$commit" ok "deployed from $REPO"

  if [ "$mode" != rollback ]; then
    # Keep this script and its timer current from the same signed commit; never on a rollback,
    # which would bring back older deploy logic. The release key is never replaced this way:
    # changing it takes setup-deploy.sh, by hand.
    if [ -f server/deploy.sh ] && sh -n server/deploy.sh; then
      install -m 0755 server/deploy.sh "$SBIN/nasphotos-deploy.new.$$"
      mv -f "$SBIN/nasphotos-deploy.new.$$" "$SBIN/nasphotos-deploy"
    fi
    for u in nasphotos-deploy.service nasphotos-deploy.timer; do
      if [ -f "server/$u" ] && ! cmp -s "server/$u" "$UNITS/$u"; then
        install -m 0644 "server/$u" "$UNITS/$u.new.$$"
        mv -f "$UNITS/$u.new.$$" "$UNITS/$u"
        systemctl daemon-reload
      fi
    done
  fi
  echo "deployed $tag"
else
  fail "update.sh failed for $tag (previous relay, Caddy and site restored)"
fi
