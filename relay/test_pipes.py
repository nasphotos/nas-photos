#!/usr/bin/env python3
"""Tests the relay's NAS links (Pipes) with a stand-in link program (fake_dumbpipe.py):
uploads to one NAS share one link, a link that fails is closed and the next upload starts a new
one, the least recently used idle link makes room, and one address cannot start links without
end. Run: python3 relay/test_pipes.py"""
import importlib.util, os, socket, stat, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
nas = socket.create_server(("127.0.0.1", 0))
threading.Thread(target=lambda: [nas.accept()[0].close() for _ in iter(int, 1)], daemon=True).start()

launcher = os.path.join(tempfile.mkdtemp(), "dumbpipe")
with open(launcher, "w") as f:
    f.write(f'#!/bin/sh\nexec "{sys.executable}" "{os.path.join(HERE, "fake_dumbpipe.py")}" "$@"\n')
os.chmod(launcher, os.stat(launcher).st_mode | stat.S_IEXEC)
os.environ.update(DUMBPIPE=launcher, FAKE_NAS=f"127.0.0.1:{nas.getsockname()[1]}",
                  MAX_PIPES="2", NEW_PIPES_PER_MINUTE="4", TEST_TARGET="")
spec = importlib.util.spec_from_file_location("relay", os.path.join(HERE, "relay.py"))
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    passed, failed = passed + bool(ok), failed + (not ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  ({detail})"))


T = lambda tail: "endpoint" + "a" * 50 + tail
pipes = relay.Pipes()
try:
    # Two uploads to a slow-starting NAS at once: both wait for the same link to be ready.
    got = []
    def one():
        got.append(pipes.take(T("slow"), "who-1"))
    threads = [threading.Thread(target=one) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check("uploads to one NAS share one link, both after it is ready",
          len(got) == 2 and got[0] == got[1] and len(pipes.open) == 1, got)
    port = got[0][1]
    socket.create_connection(("127.0.0.1", port), timeout=1).close()
    pipes.give_back(T("slow")); pipes.give_back(T("slow"))

    try:
        pipes.take(T("dead"), "who-1")
        check("a link that never starts is refused", False, "no error")
    except ConnectionError as e:
        check("a link that never starts is refused, its last words cut of codes",
              T("dead") not in str(e) and "<code>" in str(e) and T("dead") not in pipes.open, str(e))

    # Asked again at once: refused straight away, with no new link program started.
    starts = sum(len(q) for q in pipes.started.values())
    t0 = time.time()
    try:
        pipes.take(T("dead"), "who-1")
        check("a link that just failed is refused at once", False, "no error")
    except ConnectionError as e:
        check("a link that just failed is refused at once, nothing started",
              "lately" in str(e) and time.time() - t0 < 0.2 and sum(len(q) for q in pipes.started.values()) == starts,
              (str(e), time.time() - t0))

    first = pipes.take(T("b"), "who-2")
    pipes.give_back(T("b"))
    pipes.broke(T("b"))
    check("a link that broke is closed", T("b") not in pipes.open)
    second = pipes.take(T("b"), "who-2")
    pipes.give_back(T("b"))
    check("the next upload starts a new link", T("b") in pipes.open and pipes.open[T("b")].alive(), (first, second))

    # MAX_PIPES is 2: "slow" (idle, oldest) and "b" are open. A third NAS closes the oldest idle one.
    pipes.open[T("slow")].used -= 100
    pipes.take(T("c"), "who-3"); pipes.give_back(T("c"))
    check("the least recently used idle link makes room", T("slow") not in pipes.open
          and set(pipes.open) == {T("b"), T("c")}, list(pipes.open))

    # All links busy: a new NAS is refused rather than closing one in use.
    pipes.take(T("b"), "who-3"); pipes.take(T("c"), "who-3")
    try:
        pipes.take(T("d"), "who-3")
        check("no room while every link is in use", False, "taken")
    except OverflowError:
        check("no room while every link is in use", True)
    pipes.give_back(T("b")); pipes.give_back(T("c"))

    # NEW_PIPES_PER_MINUTE is 4: one address cannot start a fifth in a minute.
    for i in range(4):
        try:
            pipes.take(T(f"r{i}"), "greedy"); pipes.give_back(T(f"r{i}"))
        except OverflowError as e:
            check("an address may start four links a minute", False, (i, e))
    try:
        pipes.take(T("r9"), "greedy")
        check("a fifth new link in a minute from one address is refused", False, "taken")
    except OverflowError:
        check("a fifth new link in a minute from one address is refused", True)
    try:
        pipes.take(T("r3"), "greedy"); pipes.give_back(T("r3"))
        check("an open link is still shared with that address", True)
    except OverflowError as e:
        check("an open link is still shared with that address", False, e)
finally:
    for t in list(pipes.open):
        pipes.close(t)
print(f"{passed} of {passed + failed} passed")
sys.exit(1 if failed else 0)
