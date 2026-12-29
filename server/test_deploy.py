#!/usr/bin/env python3
"""Tests server/deploy.sh against a local git repository and a stand-in GitHub API: only the
newest release whose tag is signed by the release key and whose checks passed gets deployed.
Run: GIT_CONFIG_NOSYSTEM=1 python3 server/test_deploy.py"""
import json, os, shutil, subprocess, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.join(HERE, "deploy.sh")
passed = failed = 0

def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1; print("PASS", name)
    else:
        failed += 1; print("FAIL", name, detail[-1500:])

def run(*a, cwd=None, env=None, check_rc=True):
    r = subprocess.run(a, cwd=cwd, env=env, capture_output=True, text=True)
    if check_rc and r.returncode:
        raise SystemExit(f"{a}: {r.stdout}{r.stderr}")
    return r

class API:
    releases = []      # tag names that have a published GitHub Release
    runs = {}          # sha -> "success" | "failure" | "in_progress"
    down = False
    event = {}         # sha -> event that ran the checks (default push)
    branch = {}        # sha -> head_branch of that run (the tag name for a tag push)
    suffix = False     # give the checks run's path GitHub's documented "@ref" suffix
    noise = 60         # scheduled watch runs on the same commit, listed before the checks run
    hits = 0           # total HTTP requests received (idle polls must hit 0)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        API.hits += 1
        if API.down:
            return self.reply({"message": "rate limited"}, 403)
        if self.path.startswith("/releases/tags/"):
            want = self.path[len("/releases/tags/"):].split("?", 1)[0]
            if want in API.releases:
                return self.reply({"tag_name": want, "draft": False, "prerelease": False})
            return self.reply({"message": "Not Found"}, 404)
        if self.path.startswith("/releases"):
            return self.reply([{"tag_name": t, "draft": False, "prerelease": False} for t in API.releases])
        if self.path.startswith("/actions/"):
            # As GitHub: /actions/runs lists every workflow's runs, newest first, one page; the
            # hourly watch adds a scheduled run on main's HEAD every hour, so on a quiet repo it
            # fills the page. /actions/workflows/checks.yml/runs?event=push lists only those.
            from urllib.parse import urlsplit, parse_qs
            u = urlsplit(self.path); q = parse_qs(u.query)
            sha = q["head_sha"][0]; per_page = int(q.get("per_page", ["30"])[0])
            c = API.runs.get(sha)
            runs = [{"path": ".github/workflows/watch.yml", "head_sha": sha, "event": "schedule",
                     "head_branch": "main", "status": "completed", "conclusion": "success"}] * API.noise
            if c is not None:
                # GitHub's docs show "<path>@<ref>"; runs seen in the wild show the bare path.
                path = ".github/workflows/checks.yml" + (f"@{API.branch.get(sha)}" if API.suffix else "")
                runs.append({
                    "path": path, "head_sha": sha,
                    "event": API.event.get(sha, "push"), "head_branch": API.branch.get(sha),
                    "status": "in_progress" if c == "in_progress" else "completed",
                    "conclusion": None if c == "in_progress" else c})
            if u.path == "/actions/workflows/checks.yml/runs":
                runs = [r for r in runs if r["path"].split("@")[0].endswith("/checks.yml")]
            elif u.path != "/actions/runs":
                return self.reply({}, 404)
            if "event" in q:
                runs = [r for r in runs if r["event"] == q["event"][0]]
            return self.reply({"workflow_runs": runs[:per_page]})
        self.reply({}, 404)

def main():
    for tool in ("git", "ssh-keygen", "flock"):
        if not shutil.which(tool):
            print("needs", tool); return 1
    t = tempfile.mkdtemp()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        key = os.path.join(t, "key"); bad = os.path.join(t, "bad")
        for k in (key, bad):
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "x", "-f", k)
        signers = os.path.join(t, "allowed-signers")
        with open(signers, "w") as f:
            f.write('release@nasphotos.app namespaces="git" ' + " ".join(open(key + ".pub").read().split()[:2]) + "\n")
        repo = os.path.join(t, "repo")
        os.makedirs(os.path.join(repo, "server")); os.makedirs(os.path.join(repo, "relay"))
        calls = os.path.join(t, "calls")
        def write_update(rc):
            with open(os.path.join(repo, "server", "update.sh"), "w") as f:
                f.write(f'#!/bin/sh\necho "$1 $2 ${{UPDATE_SRC:+src}}" >> "{calls}"\nexit {rc}\n')
        for n in ("deploy.sh", "nasphotos-deploy.service", "nasphotos-deploy.timer"):
            shutil.copy(os.path.join(HERE, n), os.path.join(repo, "server", n))
        g = ["git", "-c", "gpg.ssh.program=ssh-keygen", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        run("git", "init", "-q", "-b", "main", cwd=repo)
        n = [0]
        def commit(rc=0):
            n[0] += 1
            write_update(rc)
            open(os.path.join(repo, "relay", "relay.py"), "w").write(f"print({n[0]})\n")
            run(*g, "add", "-A", cwd=repo); run(*g, "commit", "-q", "-m", f"c{n[0]}", cwd=repo)
            return run("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()
        def tag(name, k=key, signed=True, msgname=None):
            API.branch[run("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()] = name
            if signed:
                run(*g, "-c", "gpg.format=ssh", "-c", f"user.signingkey={k}", "tag", "-s", name, "-m", name, cwd=repo)
            else:
                run(*g, "tag", "-a", name, "-m", name, cwd=repo)

        state = os.path.join(t, "state"); sbin = os.path.join(t, "sbin"); units = os.path.join(t, "units"); bin_ = os.path.join(t, "bin")
        for d in (sbin, units, bin_): os.makedirs(d)
        open(os.path.join(bin_, "systemctl"), "w").write("#!/bin/sh\nexit 0\n"); os.chmod(os.path.join(bin_, "systemctl"), 0o755)
        env = dict(os.environ, PATH=bin_ + os.pathsep + os.environ["PATH"],
                   NASPHOTOS_STATE=state, NASPHOTOS_SIGNERS=signers,
                   NASPHOTOS_SBIN=sbin, NASPHOTOS_UNITS=units,
                   NASPHOTOS_SOURCES=f"new http://127.0.0.1:{srv.server_port} file://{repo}",
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        def deploy(*a): return run("sh", DEPLOY, *a, env=env, check_rc=False)
        def st(name):
            try: return open(os.path.join(state, name)).read().strip()
            except FileNotFoundError: return None
        def ncalls():
            try: return len(open(calls).read().splitlines())
            except FileNotFoundError: return 0
        def status(): return json.load(open(os.path.join(state, "public", "deploy.json")))
        deploy_bin = os.path.join(sbin, "nasphotos-deploy")
        out = lambda r: r.stdout + r.stderr

        r = deploy(); check("no release: nothing", r.returncode == 0 and ncalls() == 0, out(r))
        check("fresh server: empty deployed and hold in deploy.json", status()["deployed"] == "" and status()["hold"] == "")

        c1 = commit(); tag("v1.0.1"); API.releases = ["v1.0.1"]
        r = deploy(); check("checks not run yet: wait, nothing recorded", r.returncode == 0 and ncalls() == 0 and st("failed-tag") is None, out(r))
        API.runs[c1] = "in_progress"
        r = deploy(); check("checks running: wait", r.returncode == 0 and ncalls() == 0 and st("failed-tag") is None, out(r))
        API.down = True
        r = deploy(); check("GitHub refusing: wait", r.returncode == 0 and ncalls() == 0 and st("failed-tag") is None, out(r))
        API.down = False; API.runs[c1] = "success"
        r = deploy()
        check("signed, checked release deploys", r.returncode == 0 and st("deployed") == "v1.0.1" and ncalls() == 1, out(r))
        sha = subprocess.run(["sha256sum", os.path.join(repo, "relay", "relay.py")], capture_output=True, text=True).stdout.split()[0]
        check("update.sh run on the verified files with commit and checksum", open(calls).read().split() == [c1, sha, "src"])
        check("deploy.json says ok, outside the site", status()["result"] == "ok" and status()["tag"] == "v1.0.1")
        check("deploy script self-installed", os.path.exists(os.path.join(sbin, "nasphotos-deploy")))
        API.suffix = True
        r = deploy(); check("same release: nothing", r.returncode == 0 and ncalls() == 1, out(r))

        c2 = commit(); tag("v1.0.2", signed=False); API.releases = ["v1.0.2", "v1.0.1"]; API.runs[c2] = "success"
        r = deploy(); check("unsigned tag refused", r.returncode != 0 and st("deployed") == "v1.0.1" and ncalls() == 1, out(r))
        check("refusal in deploy.json", status()["result"] == "failed")

        c3 = commit(); tag("v1.0.3", k=bad); API.releases = ["v1.0.3"] + API.releases; API.runs[c3] = "success"
        r = deploy(); check("tag signed by another key refused", r.returncode != 0 and st("deployed") == "v1.0.1", out(r))

        # A stolen account re-pushes the signed v1.0.1 tag object under a bigger name.
        obj = run("git", "rev-parse", "refs/tags/v1.0.1", cwd=repo).stdout.strip()
        run("git", "update-ref", "refs/tags/v9.0.0", obj, cwd=repo)
        API.releases = ["v9.0.0"] + API.releases
        r = deploy(); check("signed tag replayed under another name refused", r.returncode != 0 and st("deployed") == "v1.0.1" and ncalls() == 1, out(r))
        run("git", "update-ref", "-d", "refs/tags/v9.0.0", cwd=repo); API.releases.remove("v9.0.0")

        c4 = commit(); tag("v1.0.4"); API.runs[c4] = "failure"; API.releases = ["v1.0.4"] + API.releases
        for i in range(3):
            r = deploy()
        check("failed checks refused, three tries", st("failed-tries") == "3" and st("deployed") == "v1.0.1" and ncalls() == 1, out(r))
        r = deploy(); check("given up on after three tries", "v1.0.4" in (st("given-up") or "") and st("deployed") == "v1.0.1", out(r))
        API.runs[c4] = "success"
        r = deploy("--retry"); check("--retry tries it again", r.returncode == 0 and st("deployed") == "v1.0.4" and ncalls() == 2, out(r))

        # A fix to an older line is listed first by GitHub (newest created) but is older by version.
        run("git", "checkout", "-q", c1, cwd=repo); c5 = commit(); tag("v1.0.3-fix" if False else "v0.9.9")
        run("git", "checkout", "-q", "main", cwd=repo); API.runs[c5] = "success"
        API.releases = ["v0.9.9"] + API.releases
        r = deploy(); check("newest by version, not by date", r.returncode == 0 and st("deployed") == "v1.0.4" and ncalls() == 2, out(r))

        r = deploy("--rollback", "v1.0.1")
        check("rollback deploys v1.0.1 and holds", r.returncode == 0 and st("deployed") == "v1.0.1" and st("hold") == "v1.0.4", out(r))
        r = deploy(); check("rollback sticks", r.returncode == 0 and st("deployed") == "v1.0.1" and ncalls() == 3, out(r))
        c6 = commit(); tag("v1.0.6"); API.runs[c6] = "success"; API.releases = ["v1.0.6"] + API.releases
        r = deploy(); check("a newer release ends the hold", r.returncode == 0 and st("deployed") == "v1.0.6" and st("hold") is None, out(r))

        c7 = commit(rc=1); tag("v1.0.7"); API.runs[c7] = "success"; API.releases = ["v1.0.7"] + API.releases
        r = deploy(); check("failed update.sh: not marked deployed", r.returncode != 0 and st("deployed") == "v1.0.6" and status()["result"] == "failed", out(r))

        # A branch with the same name as a tag must not stand in for it.
        c8 = commit(); tag("v1.0.8"); API.runs[c8] = "success"; API.releases = ["v1.0.8"] + API.releases
        run(*g, "branch", "v1.0.8", c1, cwd=repo)
        r = deploy(); check("branch named like the tag ignored", r.returncode == 0 and st("deployed") == "v1.0.8", out(r))
        check("the tag's commit installed", open(calls).read().splitlines()[-1].split()[0] == c8)

        for bad_tag in ("v1.0.9v", "v1.0.9.1", "v01.0.9"):
            API.releases = [bad_tag]
            r = deploy(); check(f"{bad_tag} not taken as a release", r.returncode == 0 and st("deployed") == "v1.0.8", out(r))
        r = deploy("--rollback", "v1;id"); check("malformed rollback tag refused", r.returncode == 2, out(r))
        check("deploy.json is valid JSON with a heartbeat", "checked" in status() and status()["deployed"] == "v1.0.8")

        # Two rollbacks in a row keep holding back the newest bad release.
        API.releases = ["v1.0.8", "v1.0.6", "v1.0.4", "v1.0.1"]
        open(deploy_bin, "w").write("newest logic\n")
        r1 = deploy("--rollback", "v1.0.6"); r2 = deploy("--rollback", "v1.0.4")
        check("two rollbacks hold the highest", st("deployed") == "v1.0.4" and st("hold") == "v1.0.8", out(r1) + out(r2))
        r = deploy(); check("held release not redeployed after two rollbacks", st("deployed") == "v1.0.4", out(r))
        check("hold shown in deploy.json", status()["hold"] == "v1.0.8")
        check("rollback did not install the older deploy script", open(deploy_bin).read() == "newest logic\n")

        # Checks that passed only in a pull request run do not count.
        c9 = commit(); tag("v1.1.0"); API.runs[c9] = "success"; API.event[c9] = "pull_request"
        API.releases = ["v1.1.0"] + API.releases
        r = deploy(); check("pull-request run does not count as the tag's checks", st("deployed") == "v1.0.4" and r.returncode == 0, out(r))
        r = deploy("--retry"); check("--retry while checks are not there reports failure", r.returncode != 0, out(r))
        API.event[c9] = "push"
        r = deploy(); check("the tag push's own run counts", st("deployed") == "v1.1.0" and st("hold") is None, out(r))

        # A bad, unsigned high release is skipped after three tries so real releases still deploy.
        c10 = commit(); tag("v99.0.0", signed=False); API.runs[c10] = "success"
        c11 = commit(); tag("v1.2.0"); API.runs[c11] = "success"
        API.releases = ["v99.0.0", "v1.2.0"] + API.releases
        for i in range(4): r = deploy()
        check("unsigned high release skipped after three tries", st("deployed") == "v1.2.0", out(r))

        # GitHub deletes checks runs after 90 days: a release deployed here before can still be
        # rolled back to, one never deployed here cannot.
        API.runs.pop(c1, None); API.runs.pop(c6, None)
        r = deploy("--rollback", "v1.0.1"); check("rollback to an old release whose runs expired", r.returncode == 0 and st("deployed") == "v1.0.1", out(r))
        run("git", "checkout", "-q", c1, cwd=repo); c12 = commit(); tag("v1.0.5")
        run("git", "checkout", "-q", "main", cwd=repo)
        r = deploy("--rollback", "v1.0.5")
        check("never-deployed release with no runs refused, says why", r.returncode != 0 and st("deployed") == "v1.0.1" and "90 days" in out(r), out(r))

        # A history entry for a tag does not vouch for the same name signed onto another commit.
        c13 = commit(); run(*g, "tag", "-d", "v1.0.1", cwd=repo); tag("v1.0.1")
        r = deploy("--rollback", "v1.0.1")
        check("history does not trust the tag moved to another commit", r.returncode != 0 and st("deployed") == "v1.0.1" and "90 days" in out(r), out(r))

        # Quotes and newlines in a message keep deploy.json valid.
        with open(os.path.join(state, "last"), "w") as f: f.write('v1"\\x\ncommit\nfailed\nsaid "no"\\\n2026\n')
        r = deploy(); 
        try: ok = status()["result"] in ("failed", "ok")
        except Exception as e: ok = False
        check("deploy.json stays valid JSON", ok)

        # Idle poll with 60 companion-* tags + companion-channel makes ZERO GitHub API calls and ignores them.
        for i in range(60):
            run(*g, "tag", f"companion-v1.0.{i}", cwd=repo)
        run(*g, "tag", "companion-channel", cwd=repo)
        # First roll back to v1.2.0 baseline -> already on v1.0.1 with hold v1.0.8, deploy v1.2.1 with 60 companion tags present!
        hits_before = API.hits
        r = deploy()
        check("idle poll with 60 companion tags makes zero API calls", r.returncode == 0 and API.hits == hits_before, (API.hits - hits_before, out(r)))
        c14 = commit(); tag("v1.2.1"); API.runs[c14] = "success"; API.releases = ["v1.2.1"] + API.releases
        r = deploy()
        check("60 companion tags do not crowd out website v1.2.1 release", r.returncode == 0 and st("deployed") == "v1.2.1", out(r))

        # Pushing >MAX_RELEASE_PROBES unreleased higher v* tags cannot starve a real signed release.
        for i in range(1, 9):
            run(*g, "tag", f"v98.0.{i}", cwd=repo)
        c15 = commit(); tag("v1.2.2"); API.runs[c15] = "success"; API.releases = ["v1.2.2"] + API.releases
        r = deploy()
        check("8 unreleased higher v* tags do not starve real release v1.2.2", r.returncode == 0 and st("deployed") == "v1.2.2", out(r))

        # Two sources: the first is asked first; the second is the way back when the first has
        # nothing newer, doesn't answer, or only has tags without a release.
        class API2(Handler):
            releases = []
            def do_GET(self):
                keep, API.releases = API.releases, API2.releases
                try: super().do_GET()
                finally: API.releases = keep
        srv2 = ThreadingHTTPServer(("127.0.0.1", 0), API2)
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        first, a1 = repo, f"http://127.0.0.1:{srv.server_port}"
        old = os.path.join(t, "old"); run("git", "clone", "-q", "--bare", first, old)
        a2 = f"http://127.0.0.1:{srv2.server_port}"
        def sources(g1): env["NASPHOTOS_SOURCES"] = f"new {a1} {g1}\nold {a2} file://{old}"
        def move(name):  # the tag exists only in the second source
            run("git", "push", "-q", "file://" + old, f"refs/tags/{name}", cwd=first)
            run(*g, "tag", "-d", name, cwd=first); API2.releases = [name] + API2.releases
        said = lambda: status()["message"]
        sources("file://" + first)
        c = commit(); tag("v1.3.0"); API.runs[c] = "success"; API.releases = ["v1.3.0"] + API.releases
        r = deploy(); check("two sources: release of the first deploys", st("deployed") == "v1.3.0" and said() == "deployed from new", out(r))
        c = commit(); tag("v1.3.1"); API.runs[c] = "success"; move("v1.3.1")
        r = deploy(); check("second source used when the first has nothing newer", st("deployed") == "v1.3.1" and said() == "deployed from old", out(r))
        r = deploy()
        check("two sources up to date: nothing happens", r.returncode == 0 and st("deployed") == "v1.3.1", out(r))
        c = commit(); tag("v1.3.2"); API.runs[c] = "success"; move("v1.3.2")
        sources("file://" + os.path.join(t, "gone"))
        r = deploy(); check("second source used when the first is gone", st("deployed") == "v1.3.2", out(r))
        r = deploy(); check("first source gone, nothing newer: says so, no failure", r.returncode == 0 and "could not list tags" in out(r), out(r))
        sources("file://" + first)
        c = commit(); tag("v1.3.3", k=bad); API.runs[c] = "success"; move("v1.3.3")
        for i in range(3): r = deploy()
        check("second source needs the release key too", st("deployed") == "v1.3.2" and "v1.3.3" in (st("given-up") or ""), out(r))
        c = commit(); tag("v1.3.4", signed=False); API.runs[c] = "success"; API.releases = ["v1.3.4"] + API.releases
        c = commit(); tag("v1.3.5"); API.runs[c] = "success"; move("v1.3.5"); API2.releases = ["v1.3.5"]
        for i in range(4): r = deploy()
        check("a bad release in the first doesn't block the second", st("deployed") == "v1.3.5", out(r))
        c = commit(); tag("v1.3.6"); API.runs[c] = "success"; API.releases = ["v1.3.6"] + API.releases
        r = deploy(); check("and the first is used again after", st("deployed") == "v1.3.6" and said() == "deployed from new", out(r))
        r = deploy("--rollback", "v1.3.1")
        check("rollback finds a release only the second has", r.returncode == 0 and st("deployed") == "v1.3.1" and st("hold") == "v1.3.6", out(r))
        srv2.shutdown()
    finally:
        srv.shutdown(); shutil.rmtree(t, ignore_errors=True)
    print(f"{passed} of {passed + failed} passed")
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
