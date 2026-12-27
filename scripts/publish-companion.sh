#!/bin/sh
# Builds, signs, and publishes a NAS Photos companion release (companion-vX.Y.Z)
# and updates the fixed companion-channel release without marking either as "latest".
#
# Usage:
#   scripts/publish-companion.sh make-keys
#   scripts/publish-companion.sh build v1.0.0 0.40.2 KEY_PATH [OUT_DIR]
#   scripts/publish-companion.sh publish v1.0.0 OUT_DIR
#
# Signing uses an OFFLINE passphrase-protected ed25519 key kept by Dante (never in git,
# never on the server, never in GitHub Actions). A second offline spare key is baked into
# companion/compose.yml from the start so a lost key never forces users to re-paste compose.yml.
set -eu

REPO="${NASPHOTOS_REPO:-nasphotos/nas-photos}"
HERE="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
WORKER="$HERE/companion/worker.sh"

# Known-good dumbpipe releases (SHA-256 of upstream linux tarballs).
dumbpipe_sha() {
  ver="$1"; arch="$2"
  case "$ver:$arch" in
    0.40.2:x86_64)  echo "25823c4fb7d10430740a1b57111108c6950c2eb901874a7ebd894bda5894089d" ;;
    0.40.2:aarch64) echo "a83c683eabf81cae3238ee7bc77169ff1e7766a4019e1ae1b61b1d4d1c5335f8" ;;
    *) echo "Unknown pinned dumbpipe checksum for $ver ($arch); add its verified SHA-256 here first." >&2; exit 1 ;;
  esac
}

is_semver() { printf '%s\n' "$1" | grep -Eqx '(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'; }
sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

cmd="${1:-}"
case "$cmd" in
  make-keys)
    echo "Run these two commands on your offline/safe machine (choose strong passphrases, store spare offline):"
    echo "  ssh-keygen -t ed25519 -C 'companion-primary@nasphotos.app' -f ~/.ssh/nasphotos-companion-primary"
    echo "  ssh-keygen -t ed25519 -C 'companion-spare@nasphotos.app'   -f ~/.ssh/nasphotos-companion-spare"
    echo "Then copy ONLY the two public lines (ssh-ed25519 AAAA...) into companion/compose.yml."
    exit 0
    ;;

  build)
    raw_ver="${2:?give version like v1.0.0}"
    dp_ver="${3:?give dumbpipe version like 0.40.2}"
    key="${4:?give path to offline signing private key}"
    out="${5:-$HERE/build/companion-$raw_ver}"

    ver="${raw_ver#v}"
    is_semver "$ver" || { echo "Version must be like v1.0.0" >&2; exit 1; }
    [ -f "$key" ] || { echo "Signing key not found: $key" >&2; exit 1; }
    [ -f "$WORKER" ] || { echo "Worker script not found: $WORKER" >&2; exit 1; }
    sh -n "$WORKER"

    rm -rf "$out"
    mkdir -p "$out"
    out="$(CDPATH='' cd -- "$out" && pwd)"
    work="$(mktemp -d)"
    trap 'rm -rf "$work"' EXIT

    printf 'product=nasphotos-companion\nversion=%s\n' "$ver" > "$out/channel.txt"

    for arch in x86_64 aarch64; do
      want_sha="$(dumbpipe_sha "$dp_ver" "$arch")"
      dp_tgz="$work/dumbpipe-$arch.tgz"
      curl -fsSL -o "$dp_tgz" "https://github.com/n0-computer/dumbpipe/releases/download/v$dp_ver/dumbpipe-v$dp_ver-linux-$arch.tar.gz"
      got_sha="$(sha256_file "$dp_tgz")"
      [ "$got_sha" = "$want_sha" ] || { echo "dumbpipe SHA-256 mismatch for $arch: got $got_sha want $want_sha" >&2; exit 1; }

      pkg_dir="$work/pkg-$arch"
      mkdir -p "$pkg_dir"
      tar xzf "$dp_tgz" -O ./dumbpipe > "$pkg_dir/dumbpipe"
      cp "$WORKER" "$pkg_dir/worker.sh"
      chmod 755 "$pkg_dir/dumbpipe" "$pkg_dir/worker.sh"

      fname="companion-v$ver-linux-$arch.tar.gz"
      # Pack via Python USTAR_FORMAT so macOS xattrs / AppleDouble ._ files are never included.
      python3 - "$out/$fname" "$pkg_dir/worker.sh" "$pkg_dir/dumbpipe" <<'PY'
import sys, tarfile
out_path, worker_p, dp_p = sys.argv[1:4]
with tarfile.open(out_path, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
    for arcname, src in (("./worker.sh", worker_p), ("./dumbpipe", dp_p)):
        ti = tarfile.TarInfo(name=arcname)
        data = open(src, "rb").read()
        ti.size = len(data)
        ti.mode = 0o755
        ti.mtime = 0
        tf.addfile(ti, open(src, "rb"))
with tarfile.open(out_path, "r:gz") as tf:
    names = sorted(m.name for m in tf.getmembers())
    assert names == ["./dumbpipe", "./worker.sh"], f"unexpected tarball members: {names}"
PY
      fsize="$(wc -c < "$out/$fname" | tr -d ' \n')"
      fsha="$(sha256_file "$out/$fname")"
      printf '%s_file=%s\n%s_size=%s\n%s_sha256=%s\n' "$arch" "$fname" "$arch" "$fsize" "$arch" "$fsha" >> "$out/channel.txt"
    done

    ssh-keygen -Y sign -f "$key" -n nasphotos-companion "$out/channel.txt"
    echo "Built and signed companion v$ver in $out:"
    ls -lh "$out"
    ;;

  publish)
    raw_ver="${2:?give version like v1.0.0}"
    out="${3:?give build output directory}"
    ver="${raw_ver#v}"
    is_semver "$ver" || { echo "Version must be like v1.0.0" >&2; exit 1; }
    for f in "companion-v$ver-linux-x86_64.tar.gz" "companion-v$ver-linux-aarch64.tar.gz" "channel.txt" "channel.txt.sig"; do
      [ -s "$out/$f" ] || { echo "Missing artifact: $out/$f" >&2; exit 1; }
    done
    tag="companion-v$ver"
    # Publish versioned companion release with --latest=false so website vX.Y.Z stays "latest".
    gh release create "$tag" \
      "$out/companion-v$ver-linux-x86_64.tar.gz" \
      "$out/companion-v$ver-linux-aarch64.tar.gz" \
      --repo "$REPO" \
      --title "Companion v$ver" \
      --notes "Signed NAS Photos companion v$ver." \
      --latest=false

    # Ensure fixed companion-channel release exists (also --latest=false) and replace its manifest + signature.
    if ! gh release view companion-channel --repo "$REPO" >/dev/null 2>&1; then
      gh release create companion-channel \
        --repo "$REPO" \
        --title "Companion Update Channel" \
        --notes "Signed current-version pointer for NAS Photos companion." \
        --latest=false
    fi
    gh release upload companion-channel "$out/channel.txt" "$out/channel.txt.sig" --repo "$REPO" --clobber
    echo "Published $tag and updated companion-channel."
    ;;

  *)
    echo "usage: $0 make-keys | build vX.Y.Z DUMBPIPE_VER KEY_PATH [OUT_DIR] | publish vX.Y.Z OUT_DIR" >&2
    exit 2
    ;;
esac
