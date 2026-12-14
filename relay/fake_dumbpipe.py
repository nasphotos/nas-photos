#!/usr/bin/env python3
"""A stand-in for `dumbpipe connect-tcp --addr HOST:PORT TICKET`, for test_pipes.py.

Listens on HOST:PORT and passes each connection to FAKE_NAS (host:port). A ticket ending in
"dead" exits at once (a link that never starts); one ending in "slow" waits a second first;
one ending in "stubborn" ignores SIGTERM (for testing SIGKILL zombie reaping)."""
import os, signal, socket, sys, threading, time

addr, ticket = sys.argv[3], sys.argv[4]
if ticket.endswith("dead"):
    print("could not dial " + ticket + " at 198.51.100.42", file=sys.stderr)
    sys.exit(1)
if ticket.endswith("stubborn"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if ticket.endswith("slow"):
    time.sleep(1)
host, port = addr.rsplit(":", 1)
nas_host, nas_port = os.environ["FAKE_NAS"].rsplit(":", 1)
listener = socket.create_server((host, int(port)))


def pump(a, b):
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


while True:
    client, _ = listener.accept()
    try:
        nas = socket.create_connection((nas_host, int(nas_port)))
    except OSError:
        client.close()
        continue
    threading.Thread(target=pump, args=(client, nas), daemon=True).start()
    threading.Thread(target=pump, args=(nas, client), daemon=True).start()
