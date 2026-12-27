#!/usr/bin/env python3
"""NAS Photos upload relay.

iOS uploads pictures in the background by itself, to one fixed web address written into the
app (Apple's PhotoKit background upload). Every user's photo server is their own NAS, reached
through the direct link (iroh) that the NAS Photos companion on the NAS offers. This relay is
that fixed address: it takes each upload iOS sends and passes it straight through the direct
link to the user's own Immich, as the multipart form Immich expects.

What passes through is never kept: the body is streamed from iOS to the NAS as it arrives,
with no file written and nothing held beyond the bytes in flight.

Request (from the app's upload extension):
  POST /upload, body = the file.
  x-nas-ticket   the NAS's connect code (iroh endpoint ticket); says where to send it
  x-immich-token the phone's own Immich upload API key, passed on; Immich decides who may upload
  x-immich-auth  "key" (or legacy "bearer")
  x-filename, x-created, x-modified (ISO 8601), x-favorite ("1"/"0")
  x-filename-encoding "percent" when x-filename is percent-encoded UTF-8 (headers are Latin-1)
  x-match        "name-time" when a copy in a NAS folder may stand for this file (see below)
  x-live         "1" for a Live Photo's still (optional; it can only make matching stricter)
Answer: 201 with x-immich-asset-id and x-immich-status ("created" or "duplicate"), or an error.

Before sending, the relay asks the NAS whether one of its folders (an Immich external library)
already holds this very file, and if so answers "duplicate" without sending it. That answer lets
the app remove the iPhone's copy, so it is given only when all of this is known: same name, kind,
moment and exact size in bytes, on show and not in the trash, and in the caller's own library
(Immich itself is asked whose it is; a partner's photo never counts). Anything unknown means the
file is sent: a second copy is harmless, a false "already there" loses a photo. A copy that was
uploaded needs no guess: the file is sent and Immich compares its checksum.

What it refuses, so it cannot be used for anything but this:
  anything but POST /upload, GET /health and OPTIONS (501: no resumable uploads, which Apple
  names as the answer for a server without them, so iOS sends whole files);
  a missing sign-in or a ticket that is not an iroh endpoint ticket;
  ambiguous or malformed framing (both Transfer-Encoding and Content-Length, duplicate
  Content-Length, or non-chunked Transfer-Encoding);
  more uploads at once than LIMIT_PER_ADDRESS from one address or LIMIT_PER_NAS to one NAS;
  more than MAX_PIPES NAS links open at once (the least recently used idle one is closed first);
  more than NEW_PIPES_PER_MINUTE new NAS links a minute from one address;
  more than MAX_THREADS requests at once in all;
  an upload slower than MIN_RATE after its first minute, or longer than MAX_UPLOAD_SECONDS;
  for DEAD_SECONDS, a connect code whose link just would not start.
Limits per address count an IPv6 address by its /64 (one customer's whole network).
A refused request's body is not read: at most DRAIN_BYTES are taken so the answer can be read,
then the connection is closed. Reads time out after READ_TIMEOUT seconds of silence.
It only ever sends to the NAS named in the request, and only to Immich's upload, search and checksum check.
Tickets and sign-ins are never logged or kept in long-lived maps; a NAS is keyed by a SHA-256
digest and named in the log by a short hash.

Links to NASes are dumbpipe processes (`dumbpipe connect-tcp`), one per NAS, kept while in use
and closed after IDLE_SECONDS, or at once when a connection through them fails. For tests,
TEST_TARGET=host:port sends every ticket there instead.
Python standard library plus the dumbpipe binary.
"""
import collections, hashlib, http.client, io, ipaddress, json, os, re, selectors, signal, socket, subprocess, threading, time, urllib.parse, uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
DUMBPIPE = os.environ.get("DUMBPIPE", "dumbpipe")
TEST_TARGET = os.environ.get("TEST_TARGET", "")
LIMIT = int(os.environ.get("LIMIT_BYTES", str(20 * 1024**3)))  # 20 GB a file
LIMIT_PER_ADDRESS = int(os.environ.get("LIMIT_PER_ADDRESS", "8"))
LIMIT_PER_NAS = int(os.environ.get("LIMIT_PER_NAS", "6"))
MAX_PIPES = int(os.environ.get("MAX_PIPES", "120"))
MAX_DEAD = int(os.environ.get("MAX_DEAD", "10000"))
MAX_STARTED = int(os.environ.get("MAX_STARTED", "10000"))
MAX_STDERR_BYTES = 4096
PIPE_START_TIMEOUT = float(os.environ.get("PIPE_START_TIMEOUT", "10.0"))
IDLE_SECONDS = int(os.environ.get("IDLE_SECONDS", "600"))
NEW_PIPES_PER_MINUTE = int(os.environ.get("NEW_PIPES_PER_MINUTE", "10"))
MAX_THREADS = int(os.environ.get("MAX_THREADS", "200"))
READ_TIMEOUT = int(os.environ.get("READ_TIMEOUT", "120"))
HEADER_TIMEOUT = float(os.environ.get("HEADER_TIMEOUT", "10"))
CHUNK_LINE_TIMEOUT = float(os.environ.get("CHUNK_LINE_TIMEOUT", "10"))
REFUSE_TIMEOUT = float(os.environ.get("REFUSE_TIMEOUT", "0.5"))
UPSTREAM_CONNECT_TIMEOUT = float(os.environ.get("UPSTREAM_CONNECT_TIMEOUT", "10"))
UPSTREAM_REPLY_TIMEOUT = float(os.environ.get("UPSTREAM_REPLY_TIMEOUT", "30"))
MAX_UPLOAD_REPLY_BYTES = int(os.environ.get("MAX_UPLOAD_REPLY_BYTES", str(64 * 1024)))
MAX_SEARCH_REPLY_BYTES = int(os.environ.get("MAX_SEARCH_REPLY_BYTES", str(512 * 1024)))
MAX_CHUNK_LINE = 4096
MAX_TRAILERS = 32
MAX_FILENAME_LEN = 255
# An upload may take at most this long in all, and after its first minute must average at least
# MIN_RATE bytes a second: a trickle cannot hold a slot for hours.
MAX_UPLOAD_SECONDS = int(os.environ.get("MAX_UPLOAD_SECONDS", str(4 * 3600)))
MIN_RATE = int(os.environ.get("MIN_RATE", str(16 * 1024)))
RATE_GRACE = int(os.environ.get("RATE_GRACE", "60"))
# A connect code whose link would not start is refused at once for this long.
DEAD_SECONDS = int(os.environ.get("DEAD_SECONDS", "180"))
DRAIN_BYTES = 64 * 1024
BIND = os.environ.get("BIND", "127.0.0.1")  # behind Caddy; nothing else should reach it
CHUNK = 64 * 1024
TICKET = re.compile(r"^endpoint[a-z2-7]{40,2000}$")  # iroh's base32 endpoint tickets
ASCII_DIGITS = re.compile(r"^[0-9]+$")
HEX_CHUNK_SIZE = re.compile(rb"^[0-9a-fA-F]{1,16}$")
CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})$")  # ISO 8601
TICKET_ANYWHERE = re.compile(r"endpoint[a-z2-7]{20,}", re.IGNORECASE)
SECRET_ANYWHERE = re.compile(
    r"(?:\b(?:[0-9a-f]{32,}|[a-z2-7]{40,}|(?:\d{1,3}\.){3}\d{1,3})\b"
    r"|(?<![A-Za-z0-9_])(?:[0-9a-f]{0,4}:){2,7}(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]{0,4})(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
SAFE_NAME = re.compile(r'["\\\x00-\x1f\x7f]')  # nothing that could break the multipart form
SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SHA1_BASE64 = re.compile(r"^[A-Za-z0-9+/]{27}=$")
ALLOWED_STATUS = frozenset(("created", "duplicate", ""))
SLACK = timedelta(hours=14)  # a copy without a time zone can read hours off


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


def ticket_key(ticket):
    """Full SHA-256 digest used as the in-memory map key so plaintext tickets are not retained."""
    return hashlib.sha256(ticket.encode()).digest()


def tag(ticket):
    return hashlib.sha256(ticket.encode()).hexdigest()[:8]


def valid_stamp(value):
    """True when `value` is a real ISO-8601 timestamp with timezone and safe year range."""
    if not value or not STAMP.match(value):
        return False
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return 1900 <= dt.year <= 2200 and dt.tzinfo is not None


def sanitize_header_value(value):
    text = str(value)
    if "\r" in text or "\n" in text or "\x00" in text:
        raise ValueError("unsafe header value")
    return text


def redact_stderr(text):
    text = TICKET_ANYWHERE.sub("<code>", text)
    text = SECRET_ANYWHERE.sub("<redacted>", text)
    return text[:200]


class _DeadlineRawIO(io.RawIOBase):
    """RawIOBase adapter for `_DeadlineSocket.makefile('rb')` without touching private socket internals."""
    def __init__(self, proxy):
        self._proxy = proxy

    def readable(self):
        return True

    def readinto(self, b):
        return self._proxy.recv_into(b)


class _DeadlineSocket:
    """Socket proxy enforcing a strict monotonic wall-clock deadline and optional send-rate check
    on every underlying recv/send syscall (including `http.client`'s status-line, header, and
    chunked-encoding `readline()` loops)."""
    def __init__(self, sock, deadline, idle_timeout, on_write=None):
        self._sock = sock
        self._deadline = deadline
        self._idle_timeout = idle_timeout
        self._on_write = on_write

    def set_deadline(self, deadline, idle_timeout=None, on_write=None):
        self._deadline = deadline
        if idle_timeout is not None:
            self._idle_timeout = idle_timeout
        self._on_write = on_write

    def _arm(self):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("upstream deadline exceeded")
        self._sock.settimeout(max(0.05, min(float(self._idle_timeout), remaining)))

    def recv(self, bufsize, flags=0):
        self._arm()
        return self._sock.recv(bufsize, flags)

    def recv_into(self, buffer, nbytes=0, flags=0):
        self._arm()
        return self._sock.recv_into(buffer, nbytes, flags)

    def send(self, data, flags=0):
        self._arm()
        n = self._sock.send(data, flags)
        if self._on_write is not None:
            self._on_write(n)
        return n

    def sendall(self, data, flags=0):
        view = memoryview(data)
        total = len(view)
        sent = 0
        while sent < total:
            step = self.send(view[sent:], flags)
            if step <= 0:
                raise ConnectionError("upstream write closed")
            sent += step

    def makefile(self, mode="r", buffering=None, *args, **kwargs):
        if "b" in mode and "r" in mode and "w" not in mode:
            buf = io.DEFAULT_BUFFER_SIZE if (buffering is None or buffering < 0) else buffering
            raw = _DeadlineRawIO(self)
            return raw if buf == 0 else io.BufferedReader(raw, buffer_size=buf)
        return self._sock.makefile(mode, buffering, *args, **kwargs)

    def settimeout(self, value):
        if value is not None:
            self._idle_timeout = value
        self._sock.settimeout(value)

    def close(self):
        self._sock.close()

    def __getattr__(self, name):
        return getattr(self._sock, name)


def read_bounded(resp, max_bytes, deadline):
    """Read an upstream HTTP response up to `max_bytes` bytes before `deadline` (monotonic)."""
    chunks = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("upstream reply timed out")
        want = min(16 * 1024, max_bytes - total + 1)
        part = resp.read1(want) if hasattr(resp, "read1") else resp.read(want)
        if not part:
            return b"".join(chunks)
        total += len(part)
        if total > max_bytes:
            raise ValueError("upstream reply too large")
        chunks.append(part)


class Gate:
    """Counts uploads in flight per key and refuses past a limit."""
    def __init__(self, limit):
        self.limit, self.now, self.lock = limit, {}, threading.Lock()

    def enter(self, key):
        with self.lock:
            if self.now.get(key, 0) >= self.limit:
                return False
            self.now[key] = self.now.get(key, 0) + 1
            return True

    def leave(self, key):
        with self.lock:
            count = self.now.get(key, 0)
            if count <= 1:
                self.now.pop(key, None)
            else:
                self.now[key] = count - 1


class _StderrDrain:
    """Single shared background reader draining dumbpipe stderr pipes into bounded ring buffers
    in memory so a noisy dumbpipe can neither block on a full pipe buffer nor exhaust /tmp disk."""
    def __init__(self):
        self._sel = selectors.DefaultSelector()
        self._lock = threading.Lock()
        self._bufs = {}  # fd -> (fileobj, bytearray)
        self._r, self._w = os.pipe()
        os.set_blocking(self._r, False)
        os.set_blocking(self._w, False)
        self._sel.register(self._r, selectors.EVENT_READ, None)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _wake(self):
        try:
            os.write(self._w, b"x")
        except OSError:
            pass

    def add(self, stream):
        buf = bytearray()
        if stream is None:
            return buf
        fd = stream.fileno()
        os.set_blocking(fd, False)
        with self._lock:
            self._bufs[fd] = (stream, buf)
            try:
                self._sel.register(fd, selectors.EVENT_READ, fd)
            except (KeyError, ValueError, OSError):
                pass
        self._wake()
        return buf

    def remove(self, stream):
        if stream is None:
            return
        try:
            fd = stream.fileno()
        except (ValueError, OSError):
            fd = None
        with self._lock:
            if fd is not None:
                try:
                    self._sel.unregister(fd)
                except (KeyError, ValueError, OSError):
                    pass
                entry = self._bufs.pop(fd, None)
                if entry is not None:
                    # Final non-blocking drain before closing so trailing error lines are kept.
                    _, buf = entry
                    while True:
                        try:
                            chunk = os.read(fd, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if len(buf) > MAX_STDERR_BYTES:
                            del buf[:-MAX_STDERR_BYTES]
            try:
                stream.close()
            except OSError:
                pass
        self._wake()

    def _run(self):
        while True:
            try:
                events = self._sel.select(timeout=1.0)
            except (OSError, ValueError):
                continue
            for key, _ in events:
                if key.fileobj == self._r:
                    try:
                        os.read(self._r, 256)
                    except OSError:
                        pass
                    continue
                fd = key.data
                with self._lock:
                    entry = self._bufs.get(fd)
                    if entry is None:
                        try:
                            self._sel.unregister(fd)
                        except (KeyError, ValueError, OSError):
                            pass
                        continue
                    stream, buf = entry
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        try:
                            self._sel.unregister(fd)
                        except (KeyError, ValueError, OSError):
                            pass
                        self._bufs.pop(fd, None)
                        continue
                    buf.extend(chunk)
                    if len(buf) > MAX_STDERR_BYTES:
                        del buf[:-MAX_STDERR_BYTES]


_STDERR_DRAIN = _StderrDrain()


class Pipe:
    """One dumbpipe process dialling one NAS, offered on a local port."""
    def __init__(self, port, proc, stderr_buf):
        self.port, self.proc, self.stderr_buf = port, proc, stderr_buf
        self.used, self.users = time.monotonic(), 0
        self.ready = threading.Event()   # set once the local port answers
        self.failed = False              # set if it never did
        self.stop_lock = threading.Lock()
        self.stopped = False

    def alive(self):
        return self.proc.poll() is None and not self.failed and not self.stopped


class Pipes:
    """One local port per NAS, each a dumbpipe process dialling that NAS's ticket.

    Every upload to a NAS shares its pipe. The first to ask starts it; the others wait on its
    `ready` event, so none is handed a port that does not answer yet. A pipe that dies or through
    which a connection fails is closed at once, so the next upload starts a fresh one."""
    def __init__(self):
        self.open, self.lock = {}, threading.Lock()  # ticket_key -> Pipe
        self.ports = set()  # currently reserved loopback ports (released only after process exit)
        self.dead = {}  # ticket_key -> monotonic deadline until when it is refused at once
        self.started = {}  # address -> deque of monotonic start times (bounded by MAX_STARTED)
        self._stop_sweep = threading.Event()
        threading.Thread(target=self.sweep, daemon=True).start()

    def _key(self, ticket_or_key):
        return ticket_or_key if isinstance(ticket_or_key, bytes) else ticket_key(ticket_or_key)

    def _reserve_port_locked(self):
        for _ in range(32):
            port = free_port()
            if port not in self.ports:
                self.ports.add(port)
                return port
        raise ConnectionError("no free loopback port for link program")

    def _release_port(self, port):
        with self.lock:
            self.ports.discard(port)

    def take(self, ticket, who=""):
        if TEST_TARGET:
            host, port = TEST_TARGET.rsplit(":", 1)
            return host, int(port), None
        key = ticket_key(ticket)
        mine = False
        evicted = None
        stale = None
        try:
            with self.lock:
                now = time.monotonic()
                if self.dead.get(key, 0) > now:
                    raise ConnectionError("link to the NAS did not start (lately)")
                pipe = self.open.get(key)
                if pipe and not pipe.alive():
                    stale = self._drop(key)
                    pipe = None
                if pipe is None:
                    self._check_new(who)
                    evicted = self._evict_one_locked()
                    pipe = self._start(ticket, key)
                    self._record_new(who)
                    mine = True
                pipe.users += 1
                pipe.used = now
        finally:
            if stale is not None:
                self._stop(stale)
            if evicted is not None:
                self._stop(evicted)
        if mine:
            self._wait_until_up(pipe)
        else:
            pipe.ready.wait(timeout=PIPE_START_TIMEOUT + 2.0)
        if pipe.ready.is_set() and pipe.alive():
            return "127.0.0.1", pipe.port, pipe
        failed_to_start = pipe.failed or not pipe.ready.is_set()
        self.give_back(pipe)
        said = self.close(key, pipe)
        if failed_to_start:
            self.mark_dead(key)
        raise ConnectionError("link to the NAS did not start" + (f": {said}" if said else ""))

    def _check_new(self, who):
        now = time.monotonic()
        times = self.started.get(who)
        if times is None:
            return
        while times and now - times[0] > 60:
            times.popleft()
        if not times:
            self.started.pop(who, None)
            return
        if len(times) >= NEW_PIPES_PER_MINUTE:
            raise OverflowError("too many new NAS links from one address")

    def _record_new(self, who):
        now = time.monotonic()
        times = self.started.get(who)
        if times is None:
            if len(self.started) >= MAX_STARTED:
                expired = [w for w, q in self.started.items() if not q or now - q[-1] > 60]
                for w in expired:
                    del self.started[w]
                while len(self.started) >= MAX_STARTED:
                    oldest = min(self.started.items(), key=lambda kv: kv[1][-1] if kv[1] else 0)[0]
                    del self.started[oldest]
            times = collections.deque()
            self.started[who] = times
        times.append(now)

    def _evict_one_locked(self):
        if len(self.open) < MAX_PIPES:
            return None
        idle = [(p.used, k) for k, p in self.open.items() if p.users <= 0]
        if not idle:
            raise OverflowError("too many NAS links open")
        _, oldest = min(idle)
        return self._drop(oldest)

    def _start(self, ticket, key):
        port = self._reserve_port_locked()
        try:
            proc = subprocess.Popen([DUMBPIPE, "connect-tcp", "--addr", f"127.0.0.1:{port}", ticket],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError as e:
            self.ports.discard(port)
            # The link program is missing or may not be run: this server's fault, said so.
            raise ConnectionError(f"link program did not run ({type(e).__name__})")
        stderr_buf = _STDERR_DRAIN.add(proc.stderr)
        pipe = Pipe(port, proc, stderr_buf)
        self.open[key] = pipe
        return pipe

    def _wait_until_up(self, pipe):
        # dumbpipe listens at once and dials the NAS on the first connection.
        deadline = time.monotonic() + PIPE_START_TIMEOUT
        while time.monotonic() < deadline:
            if pipe.proc.poll() is not None:
                break
            try:
                remaining = max(0.05, min(0.2, deadline - time.monotonic()))
                socket.create_connection(("127.0.0.1", pipe.port), timeout=remaining).close()
                # Re-verify our own process is still alive (guards against external port collision).
                if pipe.proc.poll() is None:
                    pipe.ready.set()
                    return
                break
            except OSError:
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        pipe.failed = True
        pipe.ready.set()  # wakes those waiting; they see it failed

    def give_back(self, pipe):
        if pipe is None:
            return
        with self.lock:
            pipe.used = time.monotonic()
            pipe.users = max(0, pipe.users - 1)

    def mark_dead(self, ticket_or_key):
        """Refuse a ticket whose link failed to start or broke before answering for DEAD_SECONDS."""
        key = self._key(ticket_or_key)
        with self.lock:
            now = time.monotonic()
            if len(self.dead) >= MAX_DEAD:
                expired = [k for k, until in self.dead.items() if until <= now]
                for k in expired:
                    del self.dead[k]
                while len(self.dead) >= MAX_DEAD:
                    oldest = min(self.dead.items(), key=lambda kv: kv[1])[0]
                    del self.dead[oldest]
            self.dead[key] = now + DEAD_SECONDS

    def broke(self, ticket_or_key, pipe=None, mark_dead=False):
        """A connection through this NAS's pipe failed: close that pipe so the next upload starts anew."""
        self.close(ticket_or_key, only=pipe)
        if mark_dead:
            self.mark_dead(ticket_or_key)

    def _drop(self, key):
        return self.open.pop(key, None)

    def close(self, ticket_or_key, only=None):
        """Stops the NAS's pipe (or `only` that pipe, if a newer one has taken its place)."""
        key = self._key(ticket_or_key)
        with self.lock:
            pipe = self.open.get(key)
            if only is None or pipe is only:
                self.open.pop(key, None)
            else:
                pipe = only
        return self._stop(pipe)

    def close_all(self):
        self._stop_sweep.set()
        with self.lock:
            pipes = list(self.open.values())
            self.open.clear()
        live = []
        for p in pipes:
            with p.stop_lock:
                if p.stopped:
                    continue
                p.stopped = True
                try:
                    p.proc.terminate()
                except OSError:
                    pass
                live.append(p)
        deadline = time.monotonic() + 4.0
        survivors = []
        try:
            for p in live:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if p.proc.poll() is None:
                        survivors.append(p)
                    continue
                try:
                    p.proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    survivors.append(p)
            for p in survivors:
                try:
                    p.proc.kill()
                except OSError:
                    pass
            kill_deadline = time.monotonic() + 2.0
            for p in survivors:
                remaining = kill_deadline - time.monotonic()
                if remaining <= 0:
                    p.proc.poll()
                    continue
                try:
                    p.proc.wait(timeout=remaining)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        finally:
            for p in live:
                _STDERR_DRAIN.remove(p.proc.stderr)
                self._release_port(p.port)

    def _stop(self, pipe):
        if not pipe:
            return ""
        with pipe.stop_lock:
            if pipe.stopped:
                return ""
            pipe.stopped = True
            try:
                pipe.proc.terminate()
            except OSError:
                pass
            # What the link program said as it stopped, for the log, with any connect code cut out.
            try:
                pipe.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    pipe.proc.kill()
                except OSError:
                    pass
                try:
                    pipe.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                _STDERR_DRAIN.remove(pipe.proc.stderr)
                self._release_port(pipe.port)
            try:
                last = bytes(pipe.stderr_buf).decode("utf-8", "replace").strip().splitlines()[-1:]
                return redact_stderr(last[0]) if last else ""
            except (OSError, ValueError):
                return ""

    def sweep_once(self):
        with self.lock:
            now = time.monotonic()
            gone = [k for k, p in self.open.items()
                    if (p.users <= 0 and now - p.used > IDLE_SECONDS) or not p.alive()]
            pipes = [self.open.pop(k) for k in gone]
            for who in [w for w, q in self.started.items() if not q or now - q[-1] > 60]:
                del self.started[who]
            for k in [k for k, until in self.dead.items() if until <= now]:
                del self.dead[k]
        for p in pipes:
            self._stop(p)

    def sweep(self):
        while not self._stop_sweep.wait(30):
            self.sweep_once()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PIPES = Pipes()
BY_ADDRESS = Gate(LIMIT_PER_ADDRESS)
BY_NAS = Gate(LIMIT_PER_NAS)


class Server(ThreadingHTTPServer):
    """Threads per request, at most MAX_THREADS at once; past that a short 503 and close."""
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, *args):
        super().__init__(*args)
        self.slots = threading.BoundedSemaphore(MAX_THREADS)
        self._active_lock = threading.Lock()
        self._active = 0
        self._idle_cond = threading.Condition(self._active_lock)

    def _enter_active(self):
        with self._active_lock:
            self._active += 1

    def _leave_active(self):
        with self._active_lock:
            self._active = max(0, self._active - 1)
            if self._active == 0:
                self._idle_cond.notify_all()

    def wait_idle(self, timeout=20.0):
        deadline = time.monotonic() + timeout
        with self._active_lock:
            while self._active > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._idle_cond.wait(timeout=remaining)
            return True

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            # Keep local /health probes (update.sh) answering even if worker threads are saturated.
            if client_address and client_address[0] in ("127.0.0.1", "::1"):
                try:
                    request.settimeout(0.5)
                    head = request.recv(32, socket.MSG_PEEK)
                    if head.startswith((b"GET /health ", b"GET /health\r", b"GET /health\n")):
                        request.recv(4096)
                        request.sendall(b"HTTP/1.1 200 OK\r\nx-relay-result: 200\r\n"
                                        b"Content-Type: text/plain\r\nContent-Length: 3\r\n"
                                        b"Connection: close\r\n\r\nok\n")
                        self.shutdown_request(request)
                        return
                except OSError:
                    pass
            try:
                request.settimeout(1.0)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nx-relay-result: relay-busy\r\n"
                                b"Retry-After: 30\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        self._enter_active()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._leave_active()
            self.slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._leave_active()
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nasphotos-relay/1"
    timeout = HEADER_TIMEOUT  # short timeout while reading request line + headers; raised for body

    def parse_request(self):
        ok = super().parse_request()
        if ok:
            try:
                self.connection.settimeout(READ_TIMEOUT)
            except OSError:
                pass
        return ok

    def log_message(self, fmt, *args):  # quiet; log() says what matters, without secrets
        pass

    def answer(self, status, body=b"", headers=None, why=""):
        """Every answer says in `x-relay-result` what happened, in a word or two and never with
        anything that names a person, a picture or a server: iOS hands an upload's failure to
        the app as response headers only, so this is how the app learns why."""
        # Always close loopback hops to Caddy so idle pooled connections never pin worker threads,
        # leak lowered chunk timeouts, or block SIGTERM wait_idle() during deploys.
        self.close_connection = True
        safe_why = sanitize_header_value(why or str(status))
        safe_headers = []
        for k, v in (headers or {}).items():
            safe_headers.append((sanitize_header_value(k), sanitize_header_value(v)))
        self.send_response(status)
        self.send_header("x-relay-result", safe_why)
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in safe_headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def address(self):
        # Behind the TLS front (Caddy) on loopback, the client's address arrives in X-Forwarded-For.
        # Only trust X-Forwarded-For when the direct peer is loopback, and take the last entry of
        # the last header line (the one Caddy appended).
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            xff = self.headers.get_all("X-Forwarded-For") or []
            if xff:
                last = xff[-1].split(",")[-1].strip()
                if last:
                    return group(last)
        return group(peer)

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health"):
            return self.answer(200, b"ok\n", {"Content-Type": "text/plain"})
        self.answer(404)

    def do_OPTIONS(self):
        self.answer(501, why="no-resumable-uploads")

    def do_PUT(self):
        self.close_connection = True
        self.answer(405)

    do_DELETE = do_PATCH = do_PUT

    def parse_framing(self):
        """Validate Transfer-Encoding / Content-Length strictly (prevents CL.TE smuggling).
        Returns (expected_length_or_None, error_status, error_body, error_why)."""
        te_headers = self.headers.get_all("Transfer-Encoding") or []
        cl_headers = self.headers.get_all("Content-Length") or []
        if te_headers and cl_headers:
            return None, 400, b'{"message":"ambiguous framing"}', "bad-framing"
        if len(cl_headers) > 1:
            return None, 400, b'{"message":"duplicate length"}', "bad-length"
        if te_headers:
            if len(te_headers) != 1 or te_headers[0].strip().lower() != "chunked":
                return None, 400, b'{"message":"unsupported transfer encoding"}', "bad-framing"
            return None, None, None, None
        if cl_headers:
            raw = cl_headers[0].strip()
            if not ASCII_DIGITS.match(raw):
                return None, 400, b'{"message":"bad length"}', "bad-length"
            length = int(raw)
            if length > LIMIT:
                return None, 413, b"", "too-large"
            return length, None, None, None
        return 0, None, None, None

    def _read_some(self, limit, deadline=None):
        """Read up to `limit` bytes from the client, enforcing wall-clock `deadline` on every recv."""
        buf = getattr(self, "_read_buf", None)
        if buf:
            take = bytes(buf[:limit])
            del buf[:limit]
            return take
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("upload timed out")
            try:
                self.connection.settimeout(max(0.05, min(float(READ_TIMEOUT), remaining)))
            except OSError:
                pass
        return self.rfile.read1(limit)

    def _readline_bounded(self, limit, deadline=None):
        """Read a single LF-terminated line up to `limit` bytes, checking wall-clock `deadline` per recv."""
        line_deadline = time.monotonic() + CHUNK_LINE_TIMEOUT
        if deadline is not None and deadline < line_deadline:
            line_deadline = deadline
        out = bytearray()
        while len(out) < limit:
            if time.monotonic() > line_deadline:
                raise TimeoutError("upload timed out")
            part = self._read_some(limit - len(out), deadline=line_deadline)
            if not part:
                break
            nl = part.find(b"\n")
            if nl != -1:
                out.extend(part[:nl + 1])
                rest = part[nl + 1:]
                if rest:
                    buf = getattr(self, "_read_buf", None)
                    if buf is None:
                        self._read_buf = bytearray(rest)
                    else:
                        buf[:0] = rest
                return bytes(out)
            out.extend(part)
        return bytes(out)

    def body_chunks(self, expected_length, piece=CHUNK, deadline=None):
        """The request body as it arrives, strictly matching validated framing."""
        if expected_length is None:
            while True:
                if deadline is not None and time.monotonic() > deadline:
                    raise TimeoutError("upload timed out")
                line = self._readline_bounded(MAX_CHUNK_LINE, deadline=deadline)
                if not line or not line.endswith(b"\n"):
                    raise ConnectionError("truncated or oversized chunk header")
                raw_size = line.split(b";", 1)[0].strip()
                if not raw_size or not HEX_CHUNK_SIZE.match(raw_size):
                    raise ConnectionError("bad chunk size")
                size = int(raw_size, 16)
                if size == 0:
                    trailers = 0
                    trailer_deadline = time.monotonic() + CHUNK_LINE_TIMEOUT
                    if deadline is not None and deadline < trailer_deadline:
                        trailer_deadline = deadline
                    while True:
                        if time.monotonic() > trailer_deadline:
                            raise TimeoutError("upload timed out")
                        tline = self._readline_bounded(MAX_CHUNK_LINE, deadline=trailer_deadline)
                        if not tline or not tline.endswith(b"\n"):
                            raise ConnectionError("truncated or oversized trailer")
                        if tline in (b"\r\n", b"\n"):
                            if getattr(self, "_read_buf", None):
                                self.close_connection = True
                            return
                        trailers += 1
                        if trailers > MAX_TRAILERS:
                            raise ConnectionError("too many trailers")
                left = size
                while left:
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError("upload timed out")
                    part = self._read_some(min(piece, left), deadline=deadline)
                    if not part:
                        raise ConnectionError("body ended early")
                    left -= len(part)
                    yield part
                crlf = self._readline_bounded(16, deadline=deadline)
                if crlf not in (b"\r\n", b"\n"):
                    raise ConnectionError("missing chunk terminator")
        else:
            left = expected_length
            while left:
                if deadline is not None and time.monotonic() > deadline:
                    raise TimeoutError("upload timed out")
                part = self._read_some(min(piece, left), deadline=deadline)
                if not part:
                    raise ConnectionError("body ended early")
                left -= len(part)
                yield part

    def metered_body(self, expected_length):
        """Yields body chunks while enforcing LIMIT, MAX_UPLOAD_SECONDS, and MIN_RATE.
        Raises MeterError(status) on limit/rate/stream failures."""
        sent = 0
        began = time.monotonic()
        deadline = began + MAX_UPLOAD_SECONDS
        try:
            for part in self.body_chunks(expected_length, deadline=deadline):
                sent += len(part)
                if sent > LIMIT:
                    raise MeterError(413)
                took = time.monotonic() - began
                if took > MAX_UPLOAD_SECONDS or (took > RATE_GRACE and sent / took < MIN_RATE):
                    raise MeterError(408)
                yield part
        except MeterError:
            raise
        except (TimeoutError, socket.timeout):
            raise MeterError(408)
        except (ConnectionError, ValueError, OSError):
            raise MeterError(400)
        if expected_length is not None and sent != expected_length:
            raise MeterError(400)

    def refuse(self, expected_length=None):
        """Before a refusal: read at most DRAIN_BYTES of the body (so a small request's sender
        is ready to read the answer), never the rest, and close the connection after."""
        self.close_connection = True
        if expected_length is None:
            # Framing wasn't validated yet; only drain if framing is unambiguously valid.
            parsed, err, _, _ = self.parse_framing()
            if err is not None:
                return
            expected_length = parsed
        try:
            deadline = time.monotonic() + REFUSE_TIMEOUT
            self.connection.settimeout(max(0.05, REFUSE_TIMEOUT))
            got = 0
            for part in self.body_chunks(expected_length, piece=16 * 1024, deadline=deadline):
                got += len(part)
                if got >= DRAIN_BYTES or time.monotonic() >= deadline:
                    break
        except (ConnectionError, ValueError, OSError, TimeoutError):
            pass

    def drain(self, expected_length):
        """Reads the whole body for a duplicate already on the NAS, with full size & rate caps.
        Returns None on success or an HTTP error status (400/408/413) if violated."""
        try:
            for _ in self.metered_body(expected_length):
                pass
            return None
        except MeterError as e:
            self.close_connection = True
            return e.status

    def do_POST(self):
        self._read_buf = bytearray()
        if self.path.split("?")[0].rstrip("/") != "/upload":
            self.refuse()
            return self.answer(404)
        expected_length, err_status, err_body, err_why = self.parse_framing()
        if err_status is not None:
            self.close_connection = True
            extra = {"Content-Type": "application/json"} if err_body else None
            return self.answer(err_status, err_body, extra, why=err_why)
        ticket = self.headers.get("x-nas-ticket", "").strip()
        token = self.headers.get("x-immich-token", "")
        if not token:
            self.refuse(expected_length)
            return self.answer(401, why="no-sign-in")
        if CTRL_CHARS.search(token):
            self.refuse(expected_length)
            return self.answer(400, b'{"message":"bad sign-in"}', {"Content-Type": "application/json"}, why="bad-sign-in")
        if not TICKET.match(ticket):
            self.refuse(expected_length)
            return self.answer(400, b'{"message":"no NAS named"}', {"Content-Type": "application/json"}, why="no-connect-code")
        who, nas, key = self.address(), tag(ticket), ticket_key(ticket)
        if not BY_ADDRESS.enter(who):
            self.refuse(expected_length)
            return self.answer(429, headers={"Retry-After": "30"}, why="busy-address")
        if not BY_NAS.enter(key):
            BY_ADDRESS.leave(who)
            self.refuse(expected_length)
            return self.answer(429, headers={"Retry-After": "30"}, why="busy-nas")
        try:
            self.relay(ticket, key, nas, token, expected_length)
        except Exception as e:  # never a dropped connection with no word why
            log("nas", nas, "relay fault:", type(e).__name__)
            self.close_connection = True
            try:
                self.answer(500, why=f"relay-fault-{type(e).__name__}")
            except OSError:
                pass
        finally:
            BY_NAS.leave(key)
            BY_ADDRESS.leave(who)

    def relay(self, ticket, key, nas, token, expected_length):
        auth = {"x-api-key": token} if self.headers.get("x-immich-auth") == "key" else {"Authorization": "Bearer " + token}
        name = self.headers.get("x-filename", "")
        if self.headers.get("x-filename-encoding", "").lower() == "percent":
            name = urllib.parse.unquote(name, errors="replace")
        name = SAFE_NAME.sub("", os.path.basename(name))[:MAX_FILENAME_LEN]
        if not name or name in (".", ".."):
            name = "upload"
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        created = self.headers.get("x-created", "")
        created = created if valid_stamp(created) else now
        modified = self.headers.get("x-modified", "")
        modified = modified if valid_stamp(modified) else created
        favorite = "true" if self.headers.get("x-favorite") == "1" else "false"
        try:
            host, port, pipe = PIPES.take(ticket, self.address())
        except (OverflowError, ConnectionError) as e:
            log("nas", nas, "not reachable:", e)
            self.refuse(expected_length)
            why = ("relay-cannot-run-link" if "did not run" in str(e) else
                   "relay-busy" if isinstance(e, OverflowError) else "link-did-not-start")
            return self.answer(503, headers={"Retry-After": "60"}, why=why)
        try:
            # Matching by name and moment is only for an unedited picture's own file; the
            # phone says so. An edit, the original under it and a Live movie share a name and
            # a moment with each other, so they go to the photo server, whose checksum is exact.
            # Without its exact length (a chunked body) or moment, nothing can be called the same.
            wants_match = (self.headers.get("x-match", "").lower() == "name-time"
                           and valid_stamp(self.headers.get("x-created", "")))
            if wants_match and expected_length is None:
                log("nas", nas, "no length given: sent without looking for a copy")
                wants_match = False
            try:
                same = same_item(host, port, auth, name, created, expected_length,
                                 live=self.headers.get("x-live") == "1") if wants_match else None
            except Unauthorized as u:
                log("nas", nas, "refused one:", u.status)
                self.refuse(expected_length)
                return self.answer(u.status, u.body, {"Content-Type": "application/json"}, why=f"photo-server-{u.status}")
            except LinkDown:
                # The link answered nothing: no point taking the body. Close the pipe and cool down the ticket.
                PIPES.broke(key, pipe, mark_dead=True)
                log("nas", nas, "not reachable through its link")
                self.refuse(expected_length)
                return self.answer(503, headers={"Retry-After": "60"}, why="nas-unreachable")
            if same:
                drain_err = self.drain(expected_length)
                if drain_err is not None:
                    why = {413: "too-large", 408: "too-slow"}.get(drain_err, "upload-broke-off")
                    return self.answer(drain_err, b"", {"Content-Type": "application/json"}, why=why)
                log("nas", nas, "already has it")
                return self.answer(201, json.dumps({"id": same, "status": "duplicate"}).encode(),
                                   {"Content-Type": "application/json", "x-immich-asset-id": same,
                                    "x-immich-status": "duplicate"}, why="already-there")
            status, reply, pipe_dead, forced_why = self.stream(host, port, auth, name, created, modified, favorite, expected_length)
        finally:
            PIPES.give_back(pipe)
        # Only a link that cannot be reached at all is closed: the other uploads to the same NAS
        # share it (Fable 8 Dec, 1.7: one stalled phone closed it under five healthy uploads).
        if pipe_dead:
            PIPES.broke(key, pipe, mark_dead=True)
        if status in (200, 201):
            try:
                data = json.loads(reply or b"{}")
            except ValueError:
                data = None
            if not isinstance(data, dict):
                log("nas", nas, "bad answer: non-object json")
                self.close_connection = True
                return self.answer(502, b'{"message":"bad photo server answer"}', {"Content-Type": "application/json"}, why="nas-bad-answer")
            raw_id = data.get("id", "")
            raw_status = data.get("status", "")
            if not isinstance(raw_id, str) or (raw_id and not SAFE_ID.match(raw_id)) or not isinstance(raw_status, str) or raw_status not in ALLOWED_STATUS:
                log("nas", nas, "bad answer: invalid id or status")
                self.close_connection = True
                return self.answer(502, b'{"message":"bad photo server answer"}', {"Content-Type": "application/json"}, why="nas-bad-answer")
            log("nas", nas, "took one:", raw_status if raw_status in ("created", "duplicate") else "other")
            return self.answer(201, reply, {"Content-Type": "application/json",
                                             "x-immich-asset-id": raw_id,
                                             "x-immich-status": raw_status}, why="sent")
        log("nas", nas, "refused one:", status)
        # 401/403 tell iOS the sign-in is wrong; anything else is worth a retry later.
        why = forced_why or {503: "nas-unreachable", 413: "too-large", 408: "too-slow", 502: "nas-broke-off"}.get(status, f"photo-server-{status}")
        if status == 400 and not reply and not forced_why:
            why = "upload-broke-off"
        extra = {"Content-Type": "application/json"}
        if status == 503:
            extra["Retry-After"] = "60"
        self.answer(status if status in (400, 401, 403, 408, 413, 503) else 502, reply or b"", extra, why=why)

    def stream(self, host, port, auth, name, created, modified, favorite, expected_length):
        """Sends the body on to Immich as it arrives, wrapped in Immich's multipart form."""
        boundary = "nasphotos-" + uuid.uuid4().hex

        def field(key, value):
            return f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        head = b"".join([field("fileCreatedAt", created), field("fileModifiedAt", modified),
                         field("isFavorite", favorite), field("filename", name)])
        # The file part's name as plain ASCII, and whole in RFC 5987 form for a name that is not
        # (Immich takes the "filename" field above first; this keeps the part well formed).
        plain = name.encode("ascii", "replace").decode().replace("?", "_")
        whole = urllib.parse.quote(name, safe="")
        head += (f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="{plain}"; '
                 f"filename*=UTF-8''{whole}\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()

        def body():
            yield head
            for part in self.metered_body(expected_length):
                yield part
            yield tail

        headers = dict(auth)
        headers.update({"Content-Type": f"multipart/form-data; boundary={boundary}", "Accept": "application/json"})
        chunked = expected_length is None
        if not chunked:
            headers["Content-Length"] = str(len(head) + expected_length + len(tail))
        conn = http.client.HTTPConnection(host, port, timeout=UPSTREAM_CONNECT_TIMEOUT)
        try:
            try:
                conn.connect()
            except OSError as e:
                # The link's own port does not answer: the link is dead.
                self.close_connection = True
                log("link to the NAS is down:", type(e).__name__)
                return 503, json.dumps({"message": "photo server not reachable"}).encode(), True, None
            began = time.monotonic()
            upload_deadline = began + MAX_UPLOAD_SECONDS
            written = [0]

            def check_write_rate(n):
                written[0] += n
                took = time.monotonic() - began
                if took > MAX_UPLOAD_SECONDS or (took > RATE_GRACE and written[0] / took < MIN_RATE):
                    raise TimeoutError("upstream write too slow")

            deadline_sock = _DeadlineSocket(conn.sock, upload_deadline, READ_TIMEOUT, on_write=check_write_rate)
            conn.sock = deadline_sock
            try:
                conn.request("POST", "/api/assets", body=body(), headers=headers, encode_chunked=chunked)
                reply_deadline = time.monotonic() + UPSTREAM_REPLY_TIMEOUT
                deadline_sock.set_deadline(reply_deadline, idle_timeout=UPSTREAM_REPLY_TIMEOUT, on_write=None)
                resp = conn.getresponse()
                data = read_bounded(resp, MAX_UPLOAD_REPLY_BYTES, reply_deadline)
                return resp.status, data, False, None
            except MeterError as e:
                # Abort BEFORE http.client can emit a terminating 0\r\n\r\n chunk so Immich
                # never commits a truncated upload; finally closes the upstream socket.
                self.close_connection = True
                return e.status, b"", False, None
            except (ValueError, TimeoutError, socket.timeout, http.client.HTTPException):
                self.close_connection = True
                log("upload answer from the NAS was unusable")
                return 502, json.dumps({"message": "bad photo server answer"}).encode(), False, "nas-bad-answer"
            except OSError as e:
                # When Immich immediately refuses (e.g., 401/403/413) while a large body is being
                # written, the write raises BrokenPipeError/ConnectionResetError even though the
                # HTTP response is already waiting in the socket buffer. Read it if present.
                if isinstance(e, (BrokenPipeError, ConnectionResetError)) and conn.sock is not None:
                    try:
                        early_deadline = time.monotonic() + 5.0
                        deadline_sock.set_deadline(early_deadline, idle_timeout=5.0, on_write=None)
                        resp = conn.getresponse()
                        data = read_bounded(resp, MAX_UPLOAD_REPLY_BYTES, early_deadline)
                        self.close_connection = True
                        return resp.status, data, False, None
                    except (OSError, http.client.HTTPException, ValueError, TimeoutError):
                        pass
                # The NAS's side broke off mid-upload; the link stays for the others.
                self.close_connection = True
                log("upload to the NAS broke off:", type(e).__name__)
                return 502, json.dumps({"message": "photo server broke off"}).encode(), False, None
        finally:
            conn.close()


class LinkDown(Exception):
    """The link to a NAS answered nothing at all."""


class Unauthorized(Exception):
    """The NAS explicitly rejected the upload token (401/403)."""
    def __init__(self, status, body):
        super().__init__(status)
        self.status = status
        self.body = body


class MeterError(Exception):
    """Incoming upload violated size, pace, or framing rules."""
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def group(address):
    """The address limits count by: an IPv6 address by its /64, anything else as it is."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def kind_of(name):
    return "VIDEO" if os.path.splitext(name)[1].lower() in (".mov", ".mp4", ".m4v", ".avi", ".3gp") else "IMAGE"


def search_body_for_same_item(name, created, size):
    """Immich v3.2+ `/api/search/metadata` body (current `filter` form, valid against OpenAPI 3.4.2).
    An older server ignores the filter, so same_item checks every answer itself."""
    when = datetime.fromisoformat(created.replace("Z", "+00:00"))
    stamp = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {
        "filter": {
            "originalFileName": {"like": name},
            "type": {"eq": kind_of(name)},
            "fileSizeInBytes": {"eq": size},
            "takenAt": {"gte": stamp(when - SLACK), "lte": stamp(when + SLACK)},
            "trashedAt": {"eq": None},
            "visibility": {"eq": "timeline"},
            "isOffline": {"eq": False},
        },
        "size": 50,
        "withExif": True,
        "orderBy": {"field": "localDateTime", "direction": "desc"},
    }


def ask_nas(host, port, auth, path, ask, deadline):
    """Immich's JSON answer to a question, or None when it gave no usable one by `deadline`
    (monotonic). Raises LinkDown when the link answers nothing and Unauthorized when Immich
    rejects the token (401/403)."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    conn = http.client.HTTPConnection(host, port, timeout=min(UPSTREAM_CONNECT_TIMEOUT, left))
    try:
        conn.connect()
    except OSError:
        conn.close()
        raise LinkDown()
    try:
        conn.sock = _DeadlineSocket(conn.sock, deadline, UPSTREAM_REPLY_TIMEOUT)
        headers = dict(auth)
        headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        conn.request("POST", path, body=json.dumps(ask), headers=headers)
        resp = conn.getresponse()
        data = read_bounded(resp, MAX_SEARCH_REPLY_BYTES, deadline)
        if resp.status in (401, 403):
            raise Unauthorized(resp.status, data)
        return json.loads(data) if resp.status == 200 else None
    except (OSError, ValueError, TimeoutError, RecursionError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def seconds_off(item, when):
    """How far the item's moment is from `when`, or None when it is another moment."""
    try:
        at = datetime.fromisoformat(item["fileCreatedAt"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    off = abs((at - when).total_seconds())
    # The same moment (two seconds either way), or that moment read in another time zone:
    # a whole number of quarter-hours off. Any other picture with this name is another one.
    drift = off % 900
    return off if off <= SLACK.total_seconds() and min(drift, 900 - drift) <= 2 else None


def is_same_file(item, name, size, live):
    """Whether an item of the search is, by all the NAS says of it, a folder's copy of this file.
    Whatever the answer leaves out counts against it."""
    text = lambda key: item[key] if isinstance(item.get(key), str) else ""
    exif = item.get("exifInfo")
    return (text("originalFileName").lower() == name.lower() and item.get("type") == kind_of(name)
            and isinstance(exif, dict) and type(exif.get("fileSizeInByte")) is int and exif["fileSizeInByte"] == size
            # Only a folder's copy: Immich knows an uploaded one by its checksum, which is exact.
            and text("libraryId") != ""
            and item.get("isTrashed") is False and item.get("isOffline") is False
            and item.get("visibility") == "timeline"
            and (not live or text("livePhotoVideoId") != "")
            and SAFE_ID.match(text("id")) and SHA1_BASE64.match(text("checksum")))


def own_ids(host, port, auth, items, deadline):
    """The ids of those items that belong to the caller. A search also answers with partners'
    photos and the upload key may not ask who its user is, but Immich's checksum check looks only
    among the caller's own assets and names the one it found (assetRepository.getByChecksums)."""
    try:
        answer = ask_nas(host, port, auth, "/api/assets/bulk-upload-check",
                         {"assets": [{"id": i["id"], "checksum": i["checksum"]} for i in items]}, deadline)
    except (Unauthorized, LinkDown):
        # A server that keeps this from an upload key, or no answer in the time left: not known,
        # so the file is sent, and the upload itself finds out about the key and the link.
        return set()
    results = answer.get("results") if isinstance(answer, dict) else None
    return {r["id"] for r in (results if isinstance(results, list) else [])
            if isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("assetId") == r["id"]
            and r.get("action") == "reject" and r.get("reason") == "duplicate" and r.get("isTrashed") is False}


def same_item(host, port, auth, name, created, size, live=False):
    """The id of the caller's own copy of this very file in a NAS folder, or None when there is
    none or it cannot be told. The phone waits meanwhile, so both questions together get
    UPSTREAM_REPLY_TIMEOUT. Raises LinkDown and Unauthorized as ask_nas does."""
    if not valid_stamp(created) or not size:
        return None
    when = datetime.fromisoformat(created.replace("Z", "+00:00"))
    deadline = time.monotonic() + UPSTREAM_REPLY_TIMEOUT
    answer = ask_nas(host, port, auth, "/api/search/metadata", search_body_for_same_item(name, created, size), deadline)
    assets = answer.get("assets") if isinstance(answer, dict) else None
    items = assets.get("items") if isinstance(assets, dict) else None
    found = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and is_same_file(item, name, size, live):
            off = seconds_off(item, when)
            if off is not None:
                found.append((off, item["id"], item))
    if not found:
        return None
    mine = own_ids(host, port, auth, [item for _, _, item in found], deadline)
    return min(((off, i) for off, i, _ in found if i in mine), default=(0, None))[1]


if __name__ == "__main__":
    log(f"listening on {BIND}:{PORT}" + (f", test target {TEST_TARGET}" if TEST_TARGET else ""))
    server = Server((BIND, PORT), Handler)
    stop_event = threading.Event()
    stop_signum = [0]

    def handle_stop(signum, _frame):
        stop_signum[0] = signum
        stop_event.set()

    def stop_watcher():
        stop_event.wait()
        log("stopping on signal", stop_signum[0])
        server.shutdown()

    threading.Thread(target=stop_watcher, daemon=True).start()
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    try:
        server.serve_forever()
    finally:
        # Stop accepting new connections immediately before draining in-flight uploads.
        server.server_close()
        server.wait_idle(timeout=20.0)
        PIPES.close_all()
