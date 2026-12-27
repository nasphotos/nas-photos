"""Runs the hourly watch's server check (.github/workflows/watch.yml) against sample deploy.json files."""
import datetime as dt, json, os, re, subprocess, sys, tempfile, textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
# The watch's server check: the heredoc that reads deploy.json (no PyYAML on the runner's Python).
yml = open(os.path.join(HERE, "..", ".github", "workflows", "watch.yml")).read()
blocks = [textwrap.dedent(b) for b in re.findall(r"<<'PY'\n(.*?)\n[ \t]*PY\n", yml, re.S)]
found = [b for b in blocks if 'json.load(open("deploy.json"))' in b]
assert len(found) == 1, f"expected one server-check block in watch.yml, found {len(found)}"
check_py = found[0]

now = dt.datetime.now(dt.timezone.utc)
iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
fresh, stale = iso(now), iso(now - dt.timedelta(hours=2))
passed = failed = 0

def case(name, state, latest, published, want_ok, want_text=""):
    global passed, failed
    with tempfile.TemporaryDirectory() as d:
        json.dump(state, open(os.path.join(d, "deploy.json"), "w"))
        r = subprocess.run([sys.executable, "-I", "-c", check_py, latest, published], cwd=d, capture_output=True, text=True)
    text = r.stdout + r.stderr
    ok = (r.returncode == 0) == want_ok and want_text in text and "Traceback" not in text
    passed += ok; failed += not ok
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f": rc {r.returncode}: {text}"))

base = dict(deployed="v1.0.2", hold="", tag="v1.0.2", commit="c", result="ok", message="deployed", at=fresh, checked=fresh)
case("up to date", base, "v1.0.2", stale, True)
case("new release, server not there yet", base, "v1.0.3", fresh, True, "waiting")
case("server behind for over an hour", base, "v1.0.3", stale, False, "newest release is v1.0.3")
case("fresh server, nothing deployed, new release", dict(base, deployed="", tag="", result=""), "v1.0.0", fresh, True, "waiting")
case("no website release yet, heartbeat fresh", base, "", "", True, "heartbeat ok")
case("no website release yet, heartbeat stale fails", dict(base, checked=stale), "", "", False, "stale or skewed")
case("forward clock skew over an hour fails", dict(base, checked=iso(now + dt.timedelta(hours=2))), "v1.0.2", stale, False, "stale or skewed")
case("held back after a rollback", dict(base, deployed="v1.0.1", hold="v1.0.3"), "v1.0.3", stale, True, "held back")
case("hold older than newest release", dict(base, deployed="v1.0.1", hold="v1.0.2"), "v1.0.3", stale, False)
case("failed deploy of the newest release", dict(base, tag="v1.0.3", result="failed", message="x"), "v1.0.3", fresh, False, "failed")
case("old failure for a deleted tag, server up to date", dict(base, tag="v99.0.0", result="failed"), "v1.0.2", stale, True)
case("server stopped looking", dict(base, checked=stale), "v1.0.2", stale, False, "stale or skewed")
case("legacy 'none' values do not crash", dict(base, deployed="none", hold="none"), "v1.0.2", fresh, True, "waiting")
print(f"{passed} of {passed + failed} passed")
sys.exit(1 if failed else 0)
