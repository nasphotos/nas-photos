#!/usr/bin/env python3
"""Generates a minimal bootstrap-only `relay/cloud-init.yaml` from single-source server files:
  - server/allowed-signers
  - server/deploy.sh
  - server/nasphotos-deploy.service
  - server/nasphotos-deploy.timer

Instead of duplicating dumbpipe checksums, relay.py, Caddyfile, and a stale subset of site/,
cloud-init installs the base packages (python3, curl, git, ufw, caddy), creates the `relay` user,
installs the signed-release deployer, and lets `nasphotos-deploy` install the newest verified
signed release on first boot.

Run:
  python3 server/build_cloud_init.py          # regenerate relay/cloud-init.yaml
  python3 server/build_cloud_init.py --check  # exit 1 if out of sync
"""
import base64
import gzip
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "relay", "cloud-init.yaml")
HETZNER_USER_DATA_MAX = 32768

HEADER = """#cloud-config
package_update: true
packages: [python3, curl, git, ufw, debian-keyring, debian-archive-keyring, apt-transport-https, gnupg]
users:
  - default
  - name: relay
    system: true
    shell: /usr/sbin/nologin
    homedir: /home/relay
write_files:
"""

FOOTER = """runcmd:
  - mkdir -p /home/relay /etc/nasphotos /var/lib/nasphotos/public && chown relay /home/relay
  - mkdir -p /etc/systemd/journald.conf.d && printf '[Journal]\\nMaxRetentionSec=7day\\nSystemMaxUse=200M\\n' > /etc/systemd/journald.conf.d/10-nasphotos.conf && systemctl restart systemd-journald || true
  - grep -q 'hidepid=' /etc/fstab || printf 'proc /proc proc defaults,hidepid=2 0 0\\n' >> /etc/fstab && mount -o remount,hidepid=2 /proc || true
  - curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  - curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt -o /etc/apt/sources.list.d/caddy-stable.list
  - apt-get update && apt-get install -y caddy
  - mkdir -p /etc/ssh/sshd_config.d && printf 'PasswordAuthentication no\\nKbdInteractiveAuthentication no\\nPermitRootLogin prohibit-password\\n' > /etc/ssh/sshd_config.d/10-nasphotos.conf && sshd -t && (systemctl reload ssh || systemctl reload sshd || true)
  - ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable
  - systemctl daemon-reload && systemctl enable --now nasphotos-deploy.timer
  - /usr/local/sbin/nasphotos-deploy || true
  - for i in $(seq 120); do getent hosts upload.nasphotos.app >/dev/null && getent hosts www.nasphotos.app >/dev/null && getent hosts nasphotos.app >/dev/null && break; sleep 30; done; sleep 60; systemctl restart caddy || true
"""


def _read(rel):
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as f:
        return f.read()


def _yaml_file(path, permissions, content, compress=False):
    if compress:
        packed = gzip.compress(content.encode("utf-8"), mtime=0)
        packed = packed[:9] + b"\xff" + packed[10:]  # "OS unknown": Python versions differ here
        payload = base64.b64encode(packed).decode("ascii")
        wrapped = "\n".join("      " + payload[i:i + 1000] for i in range(0, len(payload), 1000))
        return (
            f"  - path: {path}\n"
            f"    permissions: '{permissions}'\n"
            f"    encoding: gz+b64\n"
            f"    content: |\n"
            f"{wrapped}\n\n"
        )
    lines = content.splitlines()
    indented = "\n".join(("      " + line if line else "") for line in lines)
    return (
        f"  - path: {path}\n"
        f"    permissions: '{permissions}'\n"
        f"    content: |\n"
        f"{indented}\n\n"
    )


def render():
    parts = [HEADER]
    parts.append(_yaml_file("/etc/nasphotos/allowed-signers", "0644", _read("server/allowed-signers")))
    parts.append(_yaml_file("/usr/local/sbin/nasphotos-deploy", "0755", _read("server/deploy.sh"), compress=True))
    parts.append(_yaml_file("/etc/systemd/system/nasphotos-deploy.service", "0644", _read("server/nasphotos-deploy.service")))
    parts.append(_yaml_file("/etc/systemd/system/nasphotos-deploy.timer", "0644", _read("server/nasphotos-deploy.timer")))
    parts.append(FOOTER)
    return "".join(parts)


def main():
    expected = render()
    size = len(expected.encode("utf-8"))
    if size > HETZNER_USER_DATA_MAX:
        print(f"FAIL: relay/cloud-init.yaml is {size} bytes, exceeding Hetzner's {HETZNER_USER_DATA_MAX}-byte user_data limit", file=sys.stderr)
        sys.exit(1)
    if "--check" in sys.argv[1:]:
        current = open(OUT, "r", encoding="utf-8").read() if os.path.exists(OUT) else ""
        if current != expected:
            print("FAIL: relay/cloud-init.yaml is out of sync; run python3 server/build_cloud_init.py", file=sys.stderr)
            sys.exit(1)
        print(f"OK: relay/cloud-init.yaml is in sync ({size} bytes <= {HETZNER_USER_DATA_MAX})")
        return
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(expected)
    print(f"Wrote {OUT} ({size} bytes <= {HETZNER_USER_DATA_MAX})")


if __name__ == "__main__":
    main()
