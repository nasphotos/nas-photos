#!/usr/bin/env python3
"""Generates `relay/cloud-init.yaml` from its single-source files:
  - relay/relay.py
  - server/nasphotos-relay.service
  - server/Caddyfile (__DOMAIN__ -> nasphotos.app)
  - store/site/index.html
  - store/site/privacy.html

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
DOMAIN = "nasphotos.app"
HETZNER_USER_DATA_MAX = 32768

HEADER = """#cloud-config
package_update: true
packages: [python3, curl, debian-keyring, debian-archive-keyring, apt-transport-https, gnupg]
users:
  - default
  - name: relay
    system: true
    shell: /usr/sbin/nologin
    homedir: /home/relay
write_files:
"""

FOOTER = """runcmd:
  - mkdir -p /home/relay && chown relay /home/relay
  - curl -fsSL -o /tmp/dumbpipe.tgz https://github.com/n0-computer/dumbpipe/releases/download/v0.40.2/dumbpipe-v0.40.2-linux-x86_64.tar.gz
  - echo '25823c4fb7d10430740a1b57111108c6950c2eb901874a7ebd894bda5894089d  /tmp/dumbpipe.tgz' | sha256sum -c - && mkdir -p /tmp/dumbpipe && tar xzf /tmp/dumbpipe.tgz -C /tmp/dumbpipe && install -m 0755 /tmp/dumbpipe/dumbpipe /usr/local/bin/dumbpipe && rm -rf /tmp/dumbpipe /tmp/dumbpipe.tgz
  - curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  - curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt -o /etc/apt/sources.list.d/caddy-stable.list
  - apt-get update && apt-get install -y caddy
  - mv /etc/caddy/Caddyfile.nasphotos /etc/caddy/Caddyfile
  - mkdir -p /etc/ssh/sshd_config.d && printf 'PasswordAuthentication no\\nKbdInteractiveAuthentication no\\nPermitRootLogin prohibit-password\\n' > /etc/ssh/sshd_config.d/10-nasphotos.conf && sshd -t && (systemctl reload ssh || systemctl reload sshd || true)
  - ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable
  - systemctl daemon-reload && systemctl enable --now nasphotos-relay && systemctl restart caddy
  - for i in $(seq 120); do getent hosts upload.nasphotos.app >/dev/null && getent hosts www.nasphotos.app >/dev/null && getent hosts nasphotos.app >/dev/null && break; sleep 30; done; sleep 60; systemctl restart caddy
"""


def _read(rel):
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as f:
        return f.read()


def _read_site(name):
    for folder in ("store/site", "site"):
        path = os.path.join(ROOT, folder, name)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
    raise FileNotFoundError(os.path.join(ROOT, "store/site", name))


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
    parts.append(_yaml_file("/opt/nasphotos-relay/relay.py", "0755", _read("relay/relay.py"), compress=True))
    parts.append(_yaml_file("/etc/systemd/system/nasphotos-relay.service", "0644", _read("server/nasphotos-relay.service")))
    caddy = _read("server/Caddyfile").replace("__DOMAIN__", DOMAIN)
    parts.append(_yaml_file("/etc/caddy/Caddyfile.nasphotos", "0644", caddy))
    parts.append(_yaml_file("/srv/site/index.html", "0644", _read_site("index.html"), compress=True))
    parts.append(_yaml_file("/srv/site/privacy.html", "0644", _read_site("privacy.html"), compress=True))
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
