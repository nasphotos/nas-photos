#!/usr/bin/env python3
"""End-to-end Docker test suite for the self-updating NAS Photos companion.

Tests the exact starter extracted from companion/compose.yml inside throw-away Alpine containers
with --cap-drop=ALL and --security-opt=no-new-privileges:true across both linux/arm64 and
linux/amd64, with real dumbpipe binaries, real ssh-keygen -Y signatures, a stand-in Immich server,
and a stand-in GitHub release host.

Run:
  python3 companion/test_companion.py                 # runs arm64 + amd64
  python3 companion/test_companion.py --arch arm64    # runs one architecture
"""
import argparse
import hashlib
import http.server
import io
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
COMPOSE = os.path.join(HERE, "compose.yml")
WORKER = os.path.join(HERE, "worker.sh")

DUMBPIPE_VER = "0.40.2"
DUMBPIPE_SHA = {
    "x86_64": "25823c4fb7d10430740a1b57111108c6950c2eb901874a7ebd894bda5894089d",
    "aarch64": "a83c683eabf81cae3238ee7bc77169ff1e7766a4019e1ae1b61b1d4d1c5335f8",
}
DOCKER_PLATFORM = {"aarch64": "linux/arm64", "x86_64": "linux/amd64"}

passed = 0
failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"PASS {name}", flush=True)
    else:
        failed += 1
        print(f"FAIL {name}: {detail[-1500:]}", flush=True)


def run(*args, check_rc=True, input_text=None, env=None):
    r = subprocess.run(args, input=input_text, capture_output=True, text=True, env=env)
    if check_rc and r.returncode != 0:
        raise RuntimeError(f"Command failed ({r.returncode}): {args}\n{r.stdout}\n{r.stderr}")
    return r


def extract_starter():
    text = open(COMPOSE, "r", encoding="utf-8").read()
    bad = [
        (i + 1, line)
        for i, line in enumerate(text.splitlines())
        if re.search(r"(?<!\$)\$(?!\$)", line)
    ]
    assert not bad, f"Unescaped single $ in compose.yml: {bad}"
    m = re.search(r"      - \|\n(.*)", text, re.S)
    assert m, "command block scalar not found in compose.yml"
    lines = [l[8:] if l.startswith("        ") else l for l in m.group(1).splitlines()]
    return "\n".join(lines).replace("$$", "$") + "\n"


def cache_dumbpipe(cache_dir, arch):
    os.makedirs(cache_dir, exist_ok=True)
    bin_path = os.path.join(cache_dir, f"dumbpipe-{DUMBPIPE_VER}-{arch}")
    if os.path.isfile(bin_path):
        return bin_path
    url = f"https://github.com/n0-computer/dumbpipe/releases/download/v{DUMBPIPE_VER}/dumbpipe-v{DUMBPIPE_VER}-linux-{arch}.tar.gz"
    tgz = os.path.join(cache_dir, f"dp-{arch}.tgz")
    urllib.request.urlretrieve(url, tgz)
    got = hashlib.sha256(open(tgz, "rb").read()).hexdigest()
    assert got == DUMBPIPE_SHA[arch], f"dumbpipe sha mismatch for {arch}: {got}"
    with tarfile.open(tgz, "r:gz") as tf:
        member = next(m for m in tf.getmembers() if os.path.basename(m.name) == "dumbpipe")
        data = tf.extractfile(member).read()
    with open(bin_path, "wb") as f:
        f.write(data)
    os.chmod(bin_path, 0o755)
    os.remove(tgz)
    return bin_path


def make_tarball(out_path, worker_bytes, dumbpipe_bytes, extra_entries=None):
    with tarfile.open(out_path, "w:gz") as tf:
        for name, data, mode in [
            ("./worker.sh", worker_bytes, 0o755),
            ("./dumbpipe", dumbpipe_bytes, 0o755),
        ]:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
        if extra_entries:
            for name, data in extra_entries:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))


def sign_file(path, key_path, namespace="nasphotos-companion"):
    sig = path + ".sig"
    if os.path.exists(sig):
        os.remove(sig)
    run("ssh-keygen", "-Y", "sign", "-f", key_path, "-n", namespace, path)
    return sig


class ReleaseServer:
    """In-memory mock of GitHub's /releases/download/ endpoint (accessible from Docker containers)."""

    def __init__(self):
        self.files = {}  # "/companion-channel/channel.txt" -> bytes
        self.down = False
        self.requests = []
        self.lock = threading.Lock()
        server = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                with server.lock:
                    server.requests.append(self.path)
                    if server.down:
                        self.send_response(503)
                        self.end_headers()
                        return
                    data = server.files.get(self.path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def set_file(self, path, data):
        with self.lock:
            self.files[path] = data

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ImmichMock:
    """Stand-in Immich HTTP server supporting /api/server/ping and a controllable slow upload."""

    def __init__(self):
        self.up = True
        self.upload_started = threading.Event()
        self.upload_release = threading.Event()
        self.lock = threading.Lock()
        mock = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if not mock.up:
                    self.connection.close()
                    return
                if self.path == "/api/server/ping":
                    body = b'{"res":"pong"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/slow-upload":
                    mock.upload_started.set()
                    mock.upload_release.wait(timeout=30)
                    body = b"ok"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.upload_release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def ensure_test_image(arch):
    plat = DOCKER_PLATFORM[arch]
    run("docker", "pull", "--platform", plat, "alpine:3.24")
    return "alpine:3.24"


def wait_for(fn, timeout=25, step=0.25):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        val = fn()
        if val:
            return val
        time.sleep(step)
    return None


def read_file(path):
    try:
        return open(path, "r", encoding="utf-8").read().strip()
    except OSError:
        return ""


def container_logs(name):
    r = run("docker", "logs", name, check_rc=False)
    return r.stdout + r.stderr


def endpoint_from_logs(name):
    logs = container_logs(name)
    m = re.findall(r"endpoint[a-z0-9]{40,}", logs)
    return m[-1] if m else None


def same_node(ep_a, ep_b):
    """Iroh endpoint tickets encode the permanent Node ID (derived from state/secret) in the
    first 62 chars and the ephemeral local UDP bind port in the tail; same Node ID + same secret
    means every existing device connect code keeps reaching this NAS."""
    return bool(ep_a and ep_b and len(ep_a) >= 62 and ep_a[:62] == ep_b[:62])


def publish_release(srv, work_dir, ver, worker_bytes, dp_bytes, key_path,
                    product="nasphotos-companion", namespace="nasphotos-companion",
                    tamper_tar=None, tamper_size=None, tamper_sha=None,
                    extra_entries=None):
    for arch in ("x86_64", "aarch64"):
        fname = f"companion-v{ver}-linux-{arch}.tar.gz"
        tpath = os.path.join(work_dir, f"{ver}-{arch}.tgz")
        make_tarball(tpath, worker_bytes, dp_bytes[arch], extra_entries=extra_entries)
        data = open(tpath, "rb").read()
        sha = hashlib.sha256(data).hexdigest()
        size = len(data)
        srv.set_file(f"/companion-v{ver}/{fname}", tamper_tar(data) if tamper_tar else data)
        if arch == "x86_64":
            x_file, x_size, x_sha = fname, tamper_size or size, tamper_sha or sha
        else:
            a_file, a_size, a_sha = fname, tamper_size or size, tamper_sha or sha
    manifest = (
        f"product={product}\n"
        f"version={ver}\n"
        f"x86_64_file={x_file}\n"
        f"x86_64_size={x_size}\n"
        f"x86_64_sha256={x_sha}\n"
        f"aarch64_file={a_file}\n"
        f"aarch64_size={a_size}\n"
        f"aarch64_sha256={a_sha}\n"
    ).encode("utf-8")
    mpath = os.path.join(work_dir, "channel.txt")
    open(mpath, "wb").write(manifest)
    spath = sign_file(mpath, key_path, namespace=namespace)
    srv.set_file("/companion-channel/channel.txt", manifest)
    srv.set_file("/companion-channel/channel.txt.sig", open(spath, "rb").read())


def start_companion(image, arch, name, state_dir, starter_path, signers_path,
                    base_url, target, auto_update="on", extra_docker_args=None,
                    check_interval=2, settle=2, defer_retry=1, max_defer=30, probe_tries=8,
                    max_fails=1, retry_cooldown=1, cap_dac=True, state_mount=None):
    run("docker", "rm", "-f", name, check_rc=False)
    cmd = [
        "docker", "run", "-d",
        "--platform", DOCKER_PLATFORM[arch],
        "--name", name,
        "--cap-drop=ALL",
    ]
    if cap_dac:
        cmd.append("--cap-add=DAC_OVERRIDE")
    cmd.extend([
        "--security-opt=no-new-privileges:true",
        "--add-host=host.docker.internal:host-gateway",
        "-v", state_mount if state_mount else f"{state_dir}:/state",
        "-v", f"{starter_path}:/starter.sh:ro",
        "-v", f"{signers_path}:/signers:ro",
        "-e", f"TARGET={target}",
        "-e", f"AUTO_UPDATE={auto_update}",
        "-e", f"COMPANION_BASE_URL={base_url}",
        "-e", "COMPANION_SIGNERS_FILE=/signers",
        "-e", f"COMPANION_CHECK_INTERVAL={check_interval}",
        "-e", "COMPANION_CHECK_JITTER=0",
        "-e", f"COMPANION_DEFER_RETRY={defer_retry}",
        "-e", f"COMPANION_MAX_DEFER={max_defer}",
        "-e", f"COMPANION_SETTLE_SECONDS={settle}",
        "-e", f"COMPANION_PROBE_TRIES={probe_tries}",
        "-e", f"COMPANION_MAX_FAILS={max_fails}",
        "-e", f"COMPANION_RETRY_COOLDOWN={retry_cooldown}",
    ])
    if extra_docker_args:
        cmd.extend(extra_docker_args)
    cmd.extend([image, "/bin/sh", "/starter.sh"])
    run(*cmd)


def stop_companion(name):
    run("docker", "stop", "-t", "5", name, check_rc=False)
    run("docker", "rm", "-f", name, check_rc=False)


def run_suite_for_arch(arch, dp_bins):
    print(f"\n=== Testing companion updater on {arch} ({DOCKER_PLATFORM[arch]}) ===", flush=True)
    image = ensure_test_image(arch)
    starter_code = extract_starter()
    worker_bytes = open(WORKER, "rb").read()
    dp_bytes = {a: open(dp_bins[a], "rb").read() for a in ("x86_64", "aarch64")}

    # Work inside $HOME so Colima shares volumes cleanly into the Linux VM.
    base_tmp = os.path.join(os.path.expanduser("~"), ".cache", "nasphotos-companion-test")
    os.makedirs(base_tmp, exist_ok=True)
    work = tempfile.mkdtemp(prefix=f"run-{arch}-", dir=base_tmp)
    srv = ReleaseServer()
    immich = ImmichMock()
    cname = f"nasphotos-comp-test-{arch}"
    base_url = f"http://host.docker.internal:{srv.port}"
    target = f"host.docker.internal:{immich.port}"

    try:
        starter_path = os.path.join(work, "starter.sh")
        open(starter_path, "w").write(starter_code)

        # Generate primary, spare, and rogue keys.
        k_prim = os.path.join(work, "primary")
        k_spare = os.path.join(work, "spare")
        k_rogue = os.path.join(work, "rogue")
        for k in (k_prim, k_spare, k_rogue):
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", k)
        signers_path = os.path.join(work, "allowed-signers")
        with open(signers_path, "w") as f:
            for k in (k_prim, k_spare):
                pub = " ".join(open(k + ".pub").read().split()[:2])
                f.write(f'companion@nasphotos.app namespaces="nasphotos-companion" {pub}\n')

        # 1. Normal first install + normal update v1.0.0 -> v1.0.1 + spare key v1.0.2
        state = os.path.join(work, "s1")
        os.makedirs(state)
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        start_companion(image, arch, cname, state, starter_path, signers_path, base_url, target)
        ep0 = wait_for(lambda: endpoint_from_logs(cname), timeout=25)
        sec0 = read_file(os.path.join(state, "secret"))
        check(f"[{arch}] first install boots v1.0.0 with connect code",
              bool(ep0) and read_file(os.path.join(state, "version")) == "1.0.0" and len(sec0) == 64,
              container_logs(cname))

        publish_release(srv, work, "1.0.1", worker_bytes, dp_bytes, k_prim)
        ok = wait_for(lambda: read_file(os.path.join(state, "version")) == "1.0.1", timeout=45)
        ep1 = endpoint_from_logs(cname)
        check(f"[{arch}] normal update v1.0.0 -> v1.0.1 keeps exact connect code",
              bool(ok) and same_node(ep1, ep0) and read_file(os.path.join(state, "secret")) == sec0,
              container_logs(cname))

        publish_release(srv, work, "1.0.2", worker_bytes, dp_bytes, k_spare)
        ok = wait_for(lambda: read_file(os.path.join(state, "version")) == "1.0.2", timeout=45)
        check(f"[{arch}] spare offline key signs v1.0.2 cleanly and keeps connect code",
              bool(ok) and same_node(endpoint_from_logs(cname), ep0) and read_file(os.path.join(state, "secret")) == sec0,
              container_logs(cname))

        # 2. Wrong signature (rogue key) refused
        publish_release(srv, work, "1.0.3", worker_bytes, dp_bytes, k_rogue)
        ok_ref = wait_for(lambda: "invalid signature" in container_logs(cname), timeout=15)
        check(f"[{arch}] wrong signature rejected, stays on v1.0.2",
              bool(ok_ref) and read_file(os.path.join(state, "version")) == "1.0.2" and same_node(endpoint_from_logs(cname), ep0),
              container_logs(cname))

        # 3. Website release (wrong product) signed by valid key refused
        publish_release(srv, work, "1.0.4", worker_bytes, dp_bytes, k_prim, product="nasphotos-website")
        ok_prod = wait_for(lambda: "unexpected manifest" in container_logs(cname), timeout=15)
        check(f"[{arch}] website release offered as companion rejected",
              bool(ok_prod) and read_file(os.path.join(state, "version")) == "1.0.2",
              container_logs(cname))

        # 4. Wrong ssh-keygen namespace rejected
        publish_release(srv, work, "1.0.5", worker_bytes, dp_bytes, k_prim, namespace="git")
        time.sleep(4)
        check(f"[{arch}] git-namespace signature rejected",
              read_file(os.path.join(state, "version")) == "1.0.2",
              container_logs(cname))

        # 5. Damaged / truncated tarball refused
        publish_release(srv, work, "1.0.6", worker_bytes, dp_bytes, k_prim, tamper_tar=lambda b: b[:100])
        ok_sz = wait_for(lambda: "size mismatch" in container_logs(cname), timeout=15)
        check(f"[{arch}] truncated download refused",
              bool(ok_sz) and read_file(os.path.join(state, "version")) == "1.0.2",
              container_logs(cname))

        # 6. Bad checksum (same size, flipped byte) refused
        publish_release(srv, work, "1.0.7", worker_bytes, dp_bytes, k_prim,
                        tamper_tar=lambda b: bytes([b[0] ^ 0xFF]) + b[1:])
        ok_sha = wait_for(lambda: "checksum mismatch" in container_logs(cname), timeout=15)
        check(f"[{arch}] checksum mismatch refused",
              bool(ok_sha) and read_file(os.path.join(state, "version")) == "1.0.2",
              container_logs(cname))

        # 7. Older version replay refused (1.0.0 while seen >= 1.0.7)
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        time.sleep(4)
        check(f"[{arch}] older version replay refused",
              read_file(os.path.join(state, "version")) == "1.0.2" and read_file(os.path.join(state, "secret")) == sec0,
              container_logs(cname))

        # 8. New version that fails to start -> throw-away probe catches it, marks failed, stays on v1.0.2
        bad_worker = b"#!/bin/sh\nexit 1\n"
        publish_release(srv, work, "1.0.8", bad_worker, dp_bytes, k_prim)
        ok_f1 = wait_for(lambda: "1.0.8" in read_file(os.path.join(state, "failed")), timeout=45)
        check(f"[{arch}] broken new version (exits on start) rejected by probe & marked failed",
              bool(ok_f1) and read_file(os.path.join(state, "version")) == "1.0.2" and same_node(endpoint_from_logs(cname), ep0),
              container_logs(cname))

        # 9. New version that starts but refuses to connect to TARGET -> probe catches it
        blackhole_worker = worker_bytes.replace(b'"$TARGET"', b'"127.0.0.1:1"')
        publish_release(srv, work, "1.0.9", blackhole_worker, dp_bytes, k_prim)
        ok_f2 = wait_for(lambda: "1.0.9" in read_file(os.path.join(state, "failed")), timeout=50)
        check(f"[{arch}] new version that does not reach Immich rejected & marked failed",
              bool(ok_f2) and read_file(os.path.join(state, "version")) == "1.0.2" and same_node(endpoint_from_logs(cname), ep0),
              container_logs(cname))

        # 10. New version that passes throw-away probe but dies on real secret -> live rollback!
        # (worker checks if IROH_SECRET == real secret and exits after 1s)
        crash_live = (
            f'#!/bin/sh\nif [ "$IROH_SECRET" = "{sec0}" ]; then sleep 1; exit 1; fi\n'.encode()
            + worker_bytes.replace(b"#!/bin/sh\n", b"")
        )
        publish_release(srv, work, "1.0.10", crash_live, dp_bytes, k_prim)
        ok_rb = wait_for(lambda: "1.0.10" in read_file(os.path.join(state, "failed")), timeout=35)
        time.sleep(3)
        check(f"[{arch}] live crash during switch rolls back to v1.0.2 with same connect code",
              bool(ok_rb) and read_file(os.path.join(state, "current")) == "1.0.2"
              and read_file(os.path.join(state, "version")) == "1.0.2"
              and same_node(endpoint_from_logs(cname), ep0)
              and read_file(os.path.join(state, "secret")) == sec0,
              container_logs(cname))

        # 11. Immich off -> does NOT switch and does NOT blame v1.0.11; when Immich returns, v1.0.11 installs!
        immich.up = False
        publish_release(srv, work, "1.0.11", worker_bytes, dp_bytes, k_prim)
        ok_def = wait_for(lambda: "Immich did not answer through current companion; deferring v1.0.11" in container_logs(cname), timeout=30)
        check(f"[{arch}] Immich off: defers v1.0.11 without marking failed",
              bool(ok_def) and "1.0.11" not in read_file(os.path.join(state, "failed"))
              and read_file(os.path.join(state, "version")) == "1.0.2",
              container_logs(cname))
        immich.up = True
        ok_rec = wait_for(lambda: read_file(os.path.join(state, "version")) == "1.0.11", timeout=35)
        check(f"[{arch}] Immich returns: deferred v1.0.11 installs cleanly with same connect code",
              bool(ok_rec) and same_node(endpoint_from_logs(cname), ep0) and read_file(os.path.join(state, "secret")) == sec0,
              container_logs(cname))

        # 12. No internet while running -> stays alive on v1.0.11
        srv.down = True
        time.sleep(4)
        r_alive = run("docker", "inspect", "-f", "{{.State.Running}}", cname)
        check(f"[{arch}] no internet while running: keeps running v1.0.11",
              r_alive.stdout.strip() == "true" and read_file(os.path.join(state, "version")) == "1.0.11",
              container_logs(cname))
        srv.down = False

        # 13. Active upload under way -> update deferred until upload finishes!
        immich.upload_started.clear()
        immich.upload_release.clear()
        ep_cur = endpoint_from_logs(cname)
        # Open a live connection through the companion's dumbpipe to /slow-upload (retry until connect-tcp binds)
        dl_proc = subprocess.Popen(
            ["docker", "exec", cname, "/bin/sh", "-c",
             f'env -u IROH_SECRET /state/releases/v1.0.11/dumbpipe connect-tcp --addr 127.0.0.1:44123 "{ep_cur}" >/dev/null 2>&1 & '
             'cp=$!; for i in 1 2 3 4 5 6 7 8 9 10; do '
             'if wget -q -T 30 -O /dev/null http://127.0.0.1:44123/slow-upload 2>/dev/null; then break; fi; sleep 1; done; '
             'kill $cp 2>/dev/null || true'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        started = immich.upload_started.wait(timeout=25)
        publish_release(srv, work, "1.0.12", worker_bytes, dp_bytes, k_prim)
        ok_busy = wait_for(lambda: "waiting for active upload to finish" in container_logs(cname), timeout=20)
        still_11 = read_file(os.path.join(state, "version")) == "1.0.11"
        immich.upload_release.set()
        dl_proc.wait(timeout=20)
        ok_after = wait_for(lambda: read_file(os.path.join(state, "version")) == "1.0.12", timeout=35)
        check(f"[{arch}] active upload defers v1.0.12 and switches once upload finishes",
              started and bool(ok_busy) and still_11 and bool(ok_after)
              and same_node(endpoint_from_logs(cname), ep0) and read_file(os.path.join(state, "secret")) == sec0,
              container_logs(cname))

        # 13b. Prove original pre-update connect code ep0 still reaches Immich through v1.0.12!
        r_old_ep = run(
            "docker", "exec", cname, "/bin/sh", "-c",
            f'env -u IROH_SECRET /state/releases/v1.0.12/dumbpipe connect-tcp --addr 127.0.0.1:44124 "{ep0}" >/dev/null 2>&1 & '
            'cp=$!; ok=1; for i in 1 2 3 4 5 6 7 8 9 10; do '
            'if wget -q -T 3 -O - http://127.0.0.1:44124/api/server/ping 2>/dev/null | grep -q pong; then ok=0; break; fi; sleep 1; done; '
            'kill $cp 2>/dev/null || true; exit $ok',
            check_rc=False
        )
        check(f"[{arch}] original pre-update connect code still connects after 4 updates",
              r_old_ep.returncode == 0, r_old_ep.stdout + r_old_ep.stderr)

        stop_companion(cname)

        # 14. Power cut mid-switch (/state/trying present on boot) -> auto rollback to prev
        open(os.path.join(state, "trying"), "w").write("1.0.99 1.0.12\n")
        open(os.path.join(state, "current"), "w").write("1.0.99\n")
        os.makedirs(os.path.join(state, "releases", "v1.0.99"), exist_ok=True)
        publish_release(srv, work, "1.0.12", worker_bytes, dp_bytes, k_prim)
        start_companion(image, arch, cname, state, starter_path, signers_path, base_url, target)
        ok_pc = wait_for(lambda: "rolling back to v1.0.12" in container_logs(cname) and same_node(endpoint_from_logs(cname), ep0), timeout=25)
        check(f"[{arch}] power cut during switch (/state/trying) rolls back to v1.0.12 with same code",
              bool(ok_pc) and not os.path.exists(os.path.join(state, "trying"))
              and "1.0.99" in read_file(os.path.join(state, "failed"))
              and read_file(os.path.join(state, "current")) == "1.0.12"
              and read_file(os.path.join(state, "secret")) == sec0,
              container_logs(cname))
        stop_companion(cname)

        # 15. AUTO_UPDATE=off -> installs first version, then stays put
        state_off = os.path.join(work, "s_off")
        os.makedirs(state_off)
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        start_companion(image, arch, cname, state_off, starter_path, signers_path, base_url, target, auto_update="off")
        ep_off = wait_for(lambda: endpoint_from_logs(cname), timeout=25)
        publish_release(srv, work, "1.0.1", worker_bytes, dp_bytes, k_prim)
        time.sleep(6)
        check(f"[{arch}] AUTO_UPDATE=off installs v1.0.0 and ignores v1.0.1",
              bool(ep_off) and read_file(os.path.join(state_off, "version")) == "1.0.0"
              and read_file(os.path.join(state_off, "current")) == "1.0.0",
              container_logs(cname))
        stop_companion(cname)

        # 16. No internet at very first start -> backs off (5s -> 10s -> 20s -> ... -> 300s) without hammering GitHub, installs once internet returns
        state_ni = os.path.join(work, "s_no_net")
        os.makedirs(state_ni)
        srv.down = True
        start_companion(image, arch, cname, state_ni, starter_path, signers_path, base_url, target)
        ok_wait = wait_for(lambda: "Waiting for internet" in container_logs(cname), timeout=15)
        with srv.lock:
            srv.requests.clear()
        time.sleep(16)
        with srv.lock:
            hits_while_offline = sum(1 for p in srv.requests if "channel.txt" in p)
        srv.down = False
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        ok_boot = wait_for(lambda: read_file(os.path.join(state_ni, "version")) == "1.0.0" and endpoint_from_logs(cname), timeout=45)
        check(f"[{arch}] offline at very first start backs off and recovers automatically when internet returns",
              bool(ok_wait) and bool(ok_boot) and 1 <= hits_while_offline <= 2,
              f"hits_16s={hits_while_offline} " + container_logs(cname))
        stop_companion(cname)

        # 17. Legacy migration (existing ./state/secret + ./state/dumbpipe-0.40.2) preserves exact connect code!
        state_leg = os.path.join(work, "s_legacy")
        os.makedirs(state_leg)
        open(os.path.join(state_leg, "secret"), "w").write(sec0 + "\n")
        os.chmod(os.path.join(state_leg, "secret"), 0o600)
        shutil.copy(dp_bins[arch], os.path.join(state_leg, "dumbpipe-0.40.2"))
        os.chmod(os.path.join(state_leg, "dumbpipe-0.40.2"), 0o755)
        # First start offline -> falls back to legacy dumbpipe-0.40.2 with exact same connect code!
        srv.down = True
        start_companion(image, arch, cname, state_leg, starter_path, signers_path, base_url, target)
        ep_leg = wait_for(lambda: endpoint_from_logs(cname), timeout=25)
        check(f"[{arch}] legacy migration offline runs dumbpipe-0.40.2 with exact same connect code",
              same_node(ep_leg, ep0) and read_file(os.path.join(state_leg, "secret")) == sec0,
              container_logs(cname))
        # Bring internet back -> upgrades cleanly from legacy to v1.0.0 with exact same connect code!
        srv.down = False
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        ok_up = wait_for(lambda: read_file(os.path.join(state_leg, "version")) == "1.0.0", timeout=35)
        check(f"[{arch}] legacy migration upgrades cleanly to v1.0.0 keeping exact connect code",
              bool(ok_up) and same_node(endpoint_from_logs(cname), ep0) and read_file(os.path.join(state_leg, "secret")) == sec0,
              container_logs(cname))
        stop_companion(cname)

        # 17b. First-file migration (adcd3d7 / iPhone 1.0: ./state/secret + unversioned ./state/dumbpipe matching 0.40.2 sha256)
        state_leg0 = os.path.join(work, "s_legacy_adcd3d7")
        os.makedirs(state_leg0)
        open(os.path.join(state_leg0, "secret"), "w").write(sec0 + "\n")
        os.chmod(os.path.join(state_leg0, "secret"), 0o600)
        shutil.copy(dp_bins[arch], os.path.join(state_leg0, "dumbpipe"))
        os.chmod(os.path.join(state_leg0, "dumbpipe"), 0o755)
        srv.down = True
        start_companion(image, arch, cname, state_leg0, starter_path, signers_path, base_url, target)
        ep_leg0 = wait_for(lambda: endpoint_from_logs(cname), timeout=25)
        check(f"[{arch}] adcd3d7 migration offline runs verified /state/dumbpipe with exact same connect code",
              same_node(ep_leg0, ep0) and read_file(os.path.join(state_leg0, "secret")) == sec0,
              container_logs(cname))
        srv.down = False
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        ok_up0 = wait_for(lambda: read_file(os.path.join(state_leg0, "version")) == "1.0.0", timeout=35)
        check(f"[{arch}] adcd3d7 migration upgrades cleanly to v1.0.0 keeping exact connect code",
              bool(ok_up0) and same_node(endpoint_from_logs(cname), ep0) and read_file(os.path.join(state_leg0, "secret")) == sec0,
              container_logs(cname))
        stop_companion(cname)

        # 17c. Tampered unversioned /state/dumbpipe (wrong sha256) must NEVER be executed!
        state_bad_leg = os.path.join(work, "s_legacy_tampered")
        os.makedirs(state_bad_leg)
        open(os.path.join(state_bad_leg, "secret"), "w").write(sec0 + "\n")
        os.chmod(os.path.join(state_bad_leg, "secret"), 0o600)
        open(os.path.join(state_bad_leg, "dumbpipe"), "wb").write(b"#!/bin/sh\necho PWNED_TAMPERED_DUMBPIPE\nexit 0\n")
        os.chmod(os.path.join(state_bad_leg, "dumbpipe"), 0o755)
        srv.down = True
        start_companion(image, arch, cname, state_bad_leg, starter_path, signers_path, base_url, target)
        ok_rej = wait_for(lambda: "Waiting for internet or a working companion release" in container_logs(cname), timeout=25)
        logs_rej = container_logs(cname)
        check(f"[{arch}] tampered /state/dumbpipe with wrong sha256 is rejected and never executed",
              bool(ok_rej) and "PWNED_TAMPERED_DUMBPIPE" not in logs_rej,
              logs_rej)
        srv.down = False
        stop_companion(cname)

        # 18. Full disk (/state on tiny 25MB exec tmpfs filled after v1.0.0) -> keeps running v1.0.0 cleanly!
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        run("docker", "rm", "-f", cname, check_rc=False)
        run(
            "docker", "run", "-d",
            "--platform", DOCKER_PLATFORM[arch],
            "--name", cname,
            "--cap-drop=ALL",
            "--cap-add=DAC_OVERRIDE",
            "--security-opt=no-new-privileges:true",
            "--add-host=host.docker.internal:host-gateway",
            "--tmpfs", "/state:rw,exec,size=25m",
            "-v", f"{starter_path}:/starter.sh:ro",
            "-v", f"{signers_path}:/signers:ro",
            "-e", f"TARGET={target}",
            "-e", "AUTO_UPDATE=on",
            "-e", f"COMPANION_BASE_URL={base_url}",
            "-e", "COMPANION_SIGNERS_FILE=/signers",
            "-e", "COMPANION_CHECK_INTERVAL=2",
            "-e", "COMPANION_CHECK_JITTER=0",
            "-e", "COMPANION_SETTLE_SECONDS=2",
            image, "/bin/sh", "/starter.sh"
        )
        ep_fd = wait_for(lambda: endpoint_from_logs(cname), timeout=45)
        # Fill remaining space on /state tmpfs so v1.0.1 download/extract hits ENOSPC
        run("docker", "exec", cname, "/bin/sh", "-c", "dd if=/dev/zero of=/state/filler bs=1M 2>/dev/null || true", check_rc=False)
        publish_release(srv, work, "1.0.1", worker_bytes, dp_bytes, k_prim)
        time.sleep(6)
        ver_fd = run("docker", "exec", cname, "cat", "/state/version", check_rc=False).stdout.strip()
        alive_fd = run("docker", "inspect", "-f", "{{.State.Running}}", cname).stdout.strip()
        stage_left = run("docker", "exec", cname, "/bin/sh", "-c", "[ -e /state/.stage ] && echo YES || echo NO").stdout.strip()
        check(f"[{arch}] full disk keeps v1.0.0 running with no leftover .stage files",
              bool(ep_fd) and alive_fd == "true" and ver_fd == "1.0.0" and stage_left == "NO",
              container_logs(cname))
        stop_companion(cname)

        # 19. Stock alpine:3.24 runtime apk add under cap_drop=ALL + cap_add=DAC_OVERRIDE + no-new-privileges boots v1.0.0!
        state_stock = os.path.join(work, "s_stock")
        os.makedirs(state_stock)
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        start_companion("alpine:3.24", arch, cname, state_stock, starter_path, signers_path, base_url, target)
        ep_stock = wait_for(lambda: endpoint_from_logs(cname), timeout=45)
        check(f"[{arch}] stock alpine:3.24 runtime apk add under cap_drop=ALL+DAC_OVERRIDE installs & boots v1.0.0",
              bool(ep_stock) and read_file(os.path.join(state_stock, "version")) == "1.0.0",
              container_logs(cname))
        # C7: verify IROH_SECRET is NOT exported in starter (/proc/1/environ) or worker.sh env, only dumbpipe.
        env_p1 = run("docker", "exec", cname, "/bin/sh", "-c", "tr '\\0' '\\n' < /proc/1/environ | grep -c '^IROH_SECRET=' || true", check_rc=False).stdout.strip()
        env_dp = run("docker", "exec", cname, "/bin/sh", "-c", "dp=$(cat /tmp/companion-dp.pid 2>/dev/null); [ -n \"$dp\" ] && tr '\\0' '\\n' < /proc/$dp/environ | grep -c '^IROH_SECRET=' || echo 0", check_rc=False).stdout.strip()
        check(f"[{arch}] C7: IROH_SECRET not exported in starter PID 1, passed only to dumbpipe",
              env_p1 == "0" and env_dp == "1", f"pid1={env_p1} dp={env_dp}")
        stop_companion(cname)

        # 20. Point 18: real Linux ext4/volume owned by UID 1000:1000 mode 755 + secret 0600 + POSIX ACLs
        vol = f"nasphotos-perm-test-{arch}-{os.getpid()}"
        run("docker", "volume", "rm", "-f", vol, check_rc=False)
        run("docker", "volume", "create", vol)
        try:
            # Seed the Linux volume with UID 1000:1000 mode 755, secret 0600, legacy dumbpipe, and POSIX ACLs.
            run(
                "docker", "run", "--rm", "--platform", DOCKER_PLATFORM[arch],
                "-v", f"{vol}:/state",
                "-v", f"{dp_bins[arch]}:/src-dp:ro",
                image, "/bin/sh", "-c",
                f'apk add -q --no-cache acl >/dev/null 2>&1 || true; '
                f'printf "%s\\n" "{sec0}" > /state/secret && chmod 600 /state/secret && '
                f'cp /src-dp /state/dumbpipe-0.40.2 && chmod 755 /state/dumbpipe-0.40.2 && '
                f'chown -R 1000:1000 /state && chmod 755 /state && '
                f'(setfacl -m u:1000:rwx /state 2>/dev/null || true)'
            )
            # 20a. Without DAC_OVERRIDE on 1000:1000 mode 755: logs clear one-line error (does not silently loop).
            publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
            start_companion(image, arch, cname, state_stock, starter_path, signers_path, base_url, target,
                            cap_dac=False, state_mount=f"{vol}:/state")
            ok_perm_err = wait_for(lambda: "Companion cannot write to /state" in container_logs(cname), timeout=20)
            check(f"[{arch}] p18: real Linux 1000:1000 mode 755 without DAC_OVERRIDE logs clear one-line error",
                  bool(ok_perm_err), container_logs(cname))
            stop_companion(cname)
            # 20b. With DAC_OVERRIDE (compose.yml): reads 1000:1000 0600 secret, preserves code, updates to v1.0.0!
            start_companion(image, arch, cname, state_stock, starter_path, signers_path, base_url, target,
                            cap_dac=True, state_mount=f"{vol}:/state")
            ok_perm_up = wait_for(
                lambda: run("docker", "exec", cname, "cat", "/state/version", check_rc=False).stdout.strip() == "1.0.0",
                timeout=40
            )
            ep_perm = endpoint_from_logs(cname)
            check(f"[{arch}] p18: real Linux 1000:1000 mode 755 + 0600 secret + ACLs with DAC_OVERRIDE upgrades cleanly",
                  bool(ok_perm_up) and same_node(ep_perm, ep0), container_logs(cname))
            stop_companion(cname)
        finally:
            run("docker", "volume", "rm", "-f", vol, check_rc=False)

        # 21. Point 21: first release trial on legacy migration and on empty /state
        # 21a. Legacy present + broken first release v1.0.0 -> starts legacy first, rejects broken v1.0.0, upgrades when v1.0.1 fixed!
        state_p21a = os.path.join(work, "s_p21a")
        os.makedirs(state_p21a)
        open(os.path.join(state_p21a, "secret"), "w").write(sec0 + "\n")
        os.chmod(os.path.join(state_p21a, "secret"), 0o600)
        shutil.copy(dp_bins[arch], os.path.join(state_p21a, "dumbpipe-0.40.2"))
        os.chmod(os.path.join(state_p21a, "dumbpipe-0.40.2"), 0o755)
        publish_release(srv, work, "1.0.0", b"#!/bin/sh\nexit 1\n", dp_bytes, k_prim)
        start_companion(image, arch, cname, state_p21a, starter_path, signers_path, base_url, target)
        ok_p21a_rej = wait_for(lambda: "1.0.0" in read_file(os.path.join(state_p21a, "failed")), timeout=40)
        ep_p21a = endpoint_from_logs(cname)
        alive_p21a = run("docker", "inspect", "-f", "{{.State.Running}}", cname).stdout.strip() == "true"
        publish_release(srv, work, "1.0.1", worker_bytes, dp_bytes, k_prim)
        ok_p21a_fix = wait_for(lambda: read_file(os.path.join(state_p21a, "version")) == "1.0.1", timeout=35)
        check(f"[{arch}] p21: legacy starts first, rejects broken v1.0.0, stays online, upgrades to v1.0.1",
              bool(ok_p21a_rej) and alive_p21a and same_node(ep_p21a, ep0) and bool(ok_p21a_fix)
              and same_node(endpoint_from_logs(cname), ep0),
              container_logs(cname))
        stop_companion(cname)

        # 21b. Empty /state + broken first release v1.0.0 -> throw-away trial fails & logs, does NOT write current; fixed v1.0.1 installs!
        state_p21b = os.path.join(work, "s_p21b")
        os.makedirs(state_p21b)
        publish_release(srv, work, "1.0.0", b"#!/bin/sh\nexit 1\n", dp_bytes, k_prim)
        start_companion(image, arch, cname, state_p21b, starter_path, signers_path, base_url, target)
        ok_p21b_rej = wait_for(lambda: "failed throw-away trial" in container_logs(cname), timeout=35)
        no_cur = not os.path.exists(os.path.join(state_p21b, "current"))
        publish_release(srv, work, "1.0.1", worker_bytes, dp_bytes, k_prim)
        ok_p21b_fix = wait_for(lambda: read_file(os.path.join(state_p21b, "version")) == "1.0.1", timeout=35)
        check(f"[{arch}] p21: empty /state trials first release, logs broken v1.0.0, installs fixed v1.0.1",
              bool(ok_p21b_rej) and no_cur and bool(ok_p21b_fix), container_logs(cname))
        stop_companion(cname)

        # 22. Point 22: orderly stop during settle (0 blame), power cut during settle (retries after cooldown), genuinely broken (banned after 3)
        state_p22 = os.path.join(work, "s_p22")
        os.makedirs(state_p22)
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        start_companion(image, arch, cname, state_p22, starter_path, signers_path, base_url, target,
                        settle=6, max_fails=3, retry_cooldown=2)
        wait_for(lambda: read_file(os.path.join(state_p22, "version")) == "1.0.0", timeout=30)
        # 22a. Orderly docker stop while v1.0.1 is in settle window -> NOT marked failed, installs cleanly on restart!
        publish_release(srv, work, "1.0.1", worker_bytes, dp_bytes, k_prim)
        saw_trying = wait_for(lambda: os.path.exists(os.path.join(state_p22, "trying")), timeout=30)
        run("docker", "stop", "-t", "5", cname, check_rc=False)
        run("docker", "rm", "-f", cname, check_rc=False)
        clean_after_stop = "1.0.1" not in read_file(os.path.join(state_p22, "failed")) and "1.0.1" not in read_file(os.path.join(state_p22, "attempts"))
        start_companion(image, arch, cname, state_p22, starter_path, signers_path, base_url, target,
                        settle=6, max_fails=3, retry_cooldown=2)
        ok_22a = wait_for(lambda: read_file(os.path.join(state_p22, "version")) == "1.0.1", timeout=40)
        check(f"[{arch}] p22: orderly stop during settle does not blame v1.0.1 and retries on restart",
              bool(saw_trying) and clean_after_stop and bool(ok_22a), container_logs(cname))

        # 22b. Power cut (SIGKILL) during settle window of v1.0.2 -> rolls back with attempt 1/3 (NOT banned!), retries after cooldown & succeeds!
        publish_release(srv, work, "1.0.2", worker_bytes, dp_bytes, k_prim)
        saw_try2 = wait_for(lambda: os.path.exists(os.path.join(state_p22, "trying")), timeout=30)
        run("docker", "kill", "-s", "KILL", cname, check_rc=False)
        run("docker", "rm", "-f", cname, check_rc=False)
        start_companion(image, arch, cname, state_p22, starter_path, signers_path, base_url, target,
                        settle=2, max_fails=3, retry_cooldown=2)
        ok_22b_rb = wait_for(lambda: "rolling back to v1.0.1" in container_logs(cname), timeout=20)
        ok_22b_retry = wait_for(lambda: read_file(os.path.join(state_p22, "version")) == "1.0.2", timeout=45)
        check(f"[{arch}] p22: power cut (SIGKILL) during settle rolls back, retries after cooldown, and succeeds",
              bool(saw_try2) and bool(ok_22b_rb) and bool(ok_22b_retry)
              and "1.0.2" not in read_file(os.path.join(state_p22, "failed")),
              container_logs(cname))

        # 22c. Genuinely broken v1.0.3 -> fails 3 attempts across cooldown and IS permanently marked failed!
        publish_release(srv, work, "1.0.3", b"#!/bin/sh\nexit 1\n", dp_bytes, k_prim)
        ok_22c = wait_for(lambda: "1.0.3" in read_file(os.path.join(state_p22, "failed")), timeout=90)
        check(f"[{arch}] p22: genuinely broken v1.0.3 banned permanently after 3 attempts",
              bool(ok_22c) and read_file(os.path.join(state_p22, "version")) == "1.0.2",
              container_logs(cname))
        stop_companion(cname)

        # 23. Point 23: post-settle rapid crash rollback (23a: newer broken -> rolls back to prev & bans newer; 23b: both fail -> stays on newer, bans neither)
        state_p23 = os.path.join(work, "s_p23")
        os.makedirs(state_p23)
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        start_companion(image, arch, cname, state_p23, starter_path, signers_path, base_url, target,
                        settle=2, max_fails=1, retry_cooldown=1,
                        extra_docker_args=["-e", "COMPANION_CRASH_LIMIT=3", "-e", "COMPANION_CRASH_WINDOW=60"])
        wait_for(lambda: read_file(os.path.join(state_p23, "version")) == "1.0.0", timeout=30)
        sec23 = read_file(os.path.join(state_p23, "secret"))
        # Worker that passes settle (2s), then crashes if /state/trigger-crash exists!
        post_crash_worker = (
            f'#!/bin/sh\n'
            f'if [ "$IROH_SECRET" = "{sec23}" ] && [ -f /state/trigger-crash ]; then\n'
            f'  (sleep 1; exit 1) &\n'
            f'  exit 1\n'
            f'fi\n'.encode()
            + worker_bytes.replace(b"#!/bin/sh\n", b"")
        )
        publish_release(srv, work, "1.0.1", post_crash_worker, dp_bytes, k_prim)
        wait_for(lambda: read_file(os.path.join(state_p23, "version")) == "1.0.1", timeout=35)
        # Now trigger post-settle rapid crashes on v1.0.1 while v1.0.0 stays healthy!
        open(os.path.join(state_p23, "trigger-crash"), "w").write("1\n")
        # Kill current worker once so restarts hit trigger-crash rapidly
        run("docker", "exec", cname, "/bin/sh", "-c", "pkill -f worker.sh || true", check_rc=False)
        ok_23a = wait_for(lambda: read_file(os.path.join(state_p23, "version")) == "1.0.0"
                          and "1.0.1" in read_file(os.path.join(state_p23, "failed")), timeout=45)
        check(f"[{arch}] p23: 3 rapid post-settle crashes roll back to v1.0.0 and mark v1.0.1 failed",
              bool(ok_23a), container_logs(cname))
        os.remove(os.path.join(state_p23, "trigger-crash"))
        stop_companion(cname)

        # 23b. External cause: both prev (v1.0.2) and newer (v1.0.3) crash when /state/external-fail exists -> keeps v1.0.3, marks neither failed!
        state_p23b = os.path.join(work, "s_p23b")
        os.makedirs(state_p23b)
        ext_worker = (
            b'#!/bin/sh\nif [ -f /state/external-fail ]; then exit 1; fi\n'
            + worker_bytes.replace(b"#!/bin/sh\n", b"")
        )
        publish_release(srv, work, "1.0.2", ext_worker, dp_bytes, k_prim)
        start_companion(image, arch, cname, state_p23b, starter_path, signers_path, base_url, target,
                        settle=2, max_fails=1, retry_cooldown=1,
                        extra_docker_args=["-e", "COMPANION_CRASH_LIMIT=3", "-e", "COMPANION_CRASH_WINDOW=60"])
        wait_for(lambda: read_file(os.path.join(state_p23b, "version")) == "1.0.2", timeout=30)
        publish_release(srv, work, "1.0.3", ext_worker, dp_bytes, k_prim)
        wait_for(lambda: read_file(os.path.join(state_p23b, "version")) == "1.0.3", timeout=35)
        open(os.path.join(state_p23b, "external-fail"), "w").write("1\n")
        run("docker", "exec", cname, "/bin/sh", "-c", "pkill -f worker.sh || true", check_rc=False)
        ok_23b = wait_for(lambda: "also failed (external cause); keeping v1.0.3" in container_logs(cname), timeout=45)
        failed_23b = read_file(os.path.join(state_p23b, "failed"))
        check(f"[{arch}] p23: external failure breaking both versions stays on v1.0.3 and marks neither failed",
              bool(ok_23b) and read_file(os.path.join(state_p23b, "current")) == "1.0.3"
              and "1.0.2" not in failed_23b and "1.0.3" not in failed_23b,
              container_logs(cname))
        stop_companion(cname)

        # 24. Security: symlink in tarball refused (unexpected archive contents)
        state_sym = os.path.join(work, "s_sym")
        os.makedirs(state_sym)
        publish_release(srv, work, "1.0.0", worker_bytes, dp_bytes, k_prim)
        start_companion(image, arch, cname, state_sym, starter_path, signers_path, base_url, target)
        wait_for(lambda: read_file(os.path.join(state_sym, "version")) == "1.0.0", timeout=30)
        # Craft a signed tarball with a symlink entry for worker.sh
        sym_buf = io.BytesIO()
        with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
            sinfo = tarfile.TarInfo(name="./worker.sh")
            sinfo.type = tarfile.SYMTYPE
            sinfo.linkname = "/etc/passwd"
            tf.addfile(sinfo)
            dinfo = tarfile.TarInfo(name="./dumbpipe")
            dinfo.size = len(dp_bytes[arch])
            dinfo.mode = 0o755
            tf.addfile(dinfo, io.BytesIO(dp_bytes[arch]))
        sym_data = sym_buf.getvalue()
        publish_release(srv, work, "1.0.1", worker_bytes, dp_bytes, k_prim,
                        tamper_tar=lambda _b: sym_data,
                        tamper_size=len(sym_data),
                        tamper_sha=hashlib.sha256(sym_data).hexdigest())
        ok_sym = wait_for(lambda: "unexpected archive contents" in container_logs(cname), timeout=20)
        check(f"[{arch}] security: symlink entry in release archive rejected",
              bool(ok_sym) and read_file(os.path.join(state_sym, "version")) == "1.0.0",
              container_logs(cname))
        stop_companion(cname)

    finally:
        stop_companion(cname)
        srv.close()
        immich.close()
        shutil.rmtree(work, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arch", choices=("aarch64", "x86_64", "all"), default="all")
    args = ap.parse_args()
    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "nasphotos-dumbpipe")
    dp_bins = {a: cache_dumbpipe(cache_dir, a) for a in ("x86_64", "aarch64")}
    arches = ("aarch64", "x86_64") if args.arch == "all" else (args.arch,)
    for a in arches:
        run_suite_for_arch(a, dp_bins)
    print(f"\nTOTAL: {passed} of {passed + failed} passed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
