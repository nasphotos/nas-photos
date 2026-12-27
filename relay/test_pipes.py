#!/usr/bin/env python3
"""Tests the relay's NAS links (Pipes) with a stand-in link program (fake_dumbpipe.py):
uploads to one NAS share one link, a link that fails is closed by Pipe identity without
corrupting replacement pipes, the least recently used idle link makes room, zombies are reaped
after SIGKILL, plaintext tickets are never held as dict keys, and one address cannot start
links without end. Run: python3 relay/test_pipes.py"""
import importlib.util, os, socket, stat, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
nas = socket.create_server(("127.0.0.1", 0))
threading.Thread(target=lambda: [nas.accept()[0].close() for _ in iter(int, 1)], daemon=True).start()

tmp_dir = tempfile.TemporaryDirectory()
launcher = os.path.join(tmp_dir.name, "dumbpipe")
with open(launcher, "w") as f:
    f.write(f'#!/bin/sh\nexec "{sys.executable}" "{os.path.join(HERE, "fake_dumbpipe.py")}" "$@"\n')
os.chmod(launcher, os.stat(launcher).st_mode | stat.S_IEXEC)
os.environ.update(DUMBPIPE=launcher, FAKE_NAS=f"127.0.0.1:{nas.getsockname()[1]}",
                  MAX_PIPES="2", NEW_PIPES_PER_MINUTE="6", IDLE_SECONDS="1", TEST_TARGET="")
spec = importlib.util.spec_from_file_location("relay", os.path.join(HERE, "relay.py"))
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    passed, failed = passed + bool(ok), failed + (not ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  ({detail})"))


T = lambda tail: "endpoint" + "a" * 50 + tail
K = lambda tail: relay.ticket_key(T(tail))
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
          len(got) == 2 and got[0][1] == got[1][1] and got[0][2] is got[1][2] and len(pipes.open) == 1, got)
    check("[S7] plaintext tickets are not stored as dict keys",
          all(isinstance(k, bytes) and T("slow").encode() not in k for k in pipes.open), list(pipes.open))
    port, slow_pipe = got[0][1], got[0][2]
    socket.create_connection(("127.0.0.1", port), timeout=1).close()
    pipes.give_back(slow_pipe); pipes.give_back(slow_pipe)

    try:
        pipes.take(T("dead"), "who-1")
        check("a link that never starts is refused", False, "no error")
    except ConnectionError as e:
        check("a link that never starts is refused, its last words cut of codes and IPs",
              T("dead") not in str(e) and "198.51.100.42" not in str(e) and "<code>" in str(e) and K("dead") not in pipes.open, str(e))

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

    # [B10] Replacement pipe identity safety: old user's give_back() and broke() never corrupt/kill Pipe2!
    _, _, pipe1_a = pipes.take(T("b"), "who-2")
    _, _, pipe1_b = pipes.take(T("b"), "who-2")
    pipes.broke(T("b"), pipe1_a)  # Request A closes Pipe1
    check("a link that broke is closed", K("b") not in pipes.open)
    _, _, pipe2 = pipes.take(T("b"), "who-2")  # Request C starts fresh Pipe2 (users == 1)
    pipes.give_back(pipe1_a)  # Request A's finally runs AFTER Pipe2 was installed
    pipes.give_back(pipe1_b)  # Request B's finally runs AFTER Pipe2 was installed
    pipes.broke(T("b"), pipe1_b)  # Request B tries to broke Pipe1
    check("[B10] stale give_back/broke on Pipe1 never corrupts or kills Pipe2",
          pipes.open.get(K("b")) is pipe2 and pipe2.users == 1 and pipe2.alive(),
          (pipes.open.get(K("b")) is pipe2, pipe2.users, pipe2.alive()))
    pipes.give_back(pipe2)

    # MAX_PIPES is 2: "slow" (idle, oldest) and "b" are open. A third NAS closes the oldest idle one.
    pipes.open[K("slow")].used -= 100
    _, _, pipe_c = pipes.take(T("c"), "who-3")
    pipes.give_back(pipe_c)
    check("the least recently used idle link makes room", K("slow") not in pipes.open
          and set(pipes.open) == {K("b"), K("c")}, list(pipes.open))

    # All links busy: a new NAS is refused rather than closing one in use (and doesn't burn rate budget).
    _, _, pb = pipes.take(T("b"), "who-3")
    _, _, pc = pipes.take(T("c"), "who-3")
    starts_before = len(pipes.started.get("who-4", ()))
    try:
        pipes.take(T("d"), "who-4")
        check("no room while every link is in use", False, "taken")
    except OverflowError:
        check("no room while every link is in use without burning rate budget",
              len(pipes.started.get("who-4", ())) == starts_before and "who-4" not in pipes.started)
    pipes.give_back(pb); pipes.give_back(pc)

    # [S1] Stubborn process ignoring SIGTERM gets SIGKILLed and reaped (no zombie: poll() is not None).
    _, _, stub = pipes.take(T("stubborn"), "who-5")
    pipes.give_back(stub)
    pipes.close(T("stubborn"), only=stub)
    check("[S1] SIGKILLed pipe process is waited and reaped (no zombie)",
          stub.proc.poll() is not None, stub.proc.poll())

    # NEW_PIPES_PER_MINUTE is 6: one address cannot start a seventh in a minute.
    for i in range(6):
        try:
            _, _, pr = pipes.take(T(f"r{i}"), "greedy")
            pipes.give_back(pr)
        except OverflowError as e:
            check("an address may start six links a minute", False, (i, e))
    try:
        pipes.take(T("r9"), "greedy")
        check("a seventh new link in a minute from one address is refused", False, "taken")
    except OverflowError:
        check("a seventh new link in a minute from one address is refused", True)
    try:
        _, _, pr3 = pipes.take(T("r5"), "greedy")
        pipes.give_back(pr3)
        check("an open link is still shared with that address", True)
    except OverflowError as e:
        check("an open link is still shared with that address", False, e)

    # [B3 R2] Pipes.take() still stops `stale` when _check_new() raises OverflowError.
    stale_pipe = pipes.open[K("r5")]
    stale_pipe.failed = True  # mark as not alive without stopping process yet
    try:
        pipes.take(T("r5"), "greedy")
        check("[B3 R2] rate-limited stale pipe take raises OverflowError", False, "did not raise")
    except OverflowError:
        check("[B3 R2] stale pipe stopped & reaped even when _check_new raises",
              stale_pipe.stopped and stale_pipe.proc.stderr.closed and stale_pipe.proc.poll() is not None,
              (stale_pipe.stopped, stale_pipe.proc.stderr.closed, stale_pipe.proc.poll()))

    # [B3 R2] Pipes.take() still stops `evicted` when _start() raises ConnectionError.
    _, _, p_keep1 = pipes.take(T("ev1"), "who-ev")
    pipes.give_back(p_keep1)
    _, _, p_keep2 = pipes.take(T("ev2"), "who-ev")
    pipes.give_back(p_keep2)
    p_keep1.used -= 200  # make p_keep1 the oldest idle pipe to be evicted
    old_dumbpipe = relay.DUMBPIPE
    relay.DUMBPIPE = "/nonexistent/dumbpipe-binary"
    try:
        pipes.take(T("ev3"), "who-ev2")
        check("[B3 R2] _start failure raises ConnectionError", False, "did not raise")
    except ConnectionError:
        check("[B3 R2] evicted pipe stopped & reaped even when _start raises",
              p_keep1.stopped and p_keep1.proc.stderr.closed and p_keep1.proc.poll() is not None,
              (p_keep1.stopped, p_keep1.proc.stderr.closed, p_keep1.proc.poll()))
    finally:
        relay.DUMBPIPE = old_dumbpipe

    # [S7 R2] Pipes.sweep_once() reaps idle pipes past IDLE_SECONDS (1 s).
    p_keep2.used = time.monotonic() - 5
    pipes.sweep_once()
    check("[S7 R2] sweep_once() reaps idle pipes",
          K("ev2") not in pipes.open and p_keep2.stopped and p_keep2.proc.poll() is not None,
          (K("ev2") in pipes.open, p_keep2.stopped, p_keep2.proc.poll()))

    # [B4] Port reservation tracks live pipe ports and releases them after stop.
    _, port_res, p_res = pipes.take(T("res"), "who-res")
    in_set = port_res in pipes.ports
    pipes.give_back(p_res)
    pipes.close(T("res"), only=p_res)
    check("[B4] port reserved while pipe lives and released on stop",
          in_set and port_res not in pipes.ports, (in_set, port_res in pipes.ports))

    # [S6] Concurrent broke() on an already-started pipe does not poison pipes.dead.
    _, _, p_br = pipes.take(T("brk"), "who-brk")
    pipes.broke(T("brk"), p_br)
    check("[S6] broke() on started pipe does not poison dead map",
          K("brk") not in pipes.dead, list(pipes.dead))
finally:
    pipes.close_all()
    nas.close()
    tmp_dir.cleanup()
print(f"{passed} of {passed + failed} passed")
sys.exit(1 if failed else 0)
