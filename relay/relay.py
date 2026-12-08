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
  x-immich-token the phone's own Immich sign-in, passed on; Immich decides who may upload
  x-immich-auth  "bearer" or "key"
  x-filename, x-created, x-modified (ISO 8601), x-favorite ("1"/"0")
  x-filename-encoding "percent" when x-filename is percent-encoded UTF-8 (headers are Latin-1)
Answer: 201 with x-immich-asset-id and x-immich-status ("created" or "duplicate"), or an error.

Before sending, the relay asks the NAS whether it already holds the same picture as another
file (same name, same kind, taken at the same moment: a copy in a NAS folder) and, if so,
answers "duplicate" without sending the file.

What it refuses, so it cannot be used for anything but this:
  anything but POST /upload, GET /health and OPTIONS (501: no resumable uploads, which Apple
  names as the answer for a server without them, so iOS sends whole files);
  a missing sign-in or a ticket that is not an iroh endpoint ticket;
  more uploads at once than LIMIT_PER_ADDRESS from one address or LIMIT_PER_NAS to one NAS;
  more than MAX_PIPES NAS links open at once (the least recently used idle one is closed first);
  more than NEW_PIPES_PER_MINUTE new NAS links a minute from one address;
  more than MAX_THREADS requests at once in all;
  an upload slower than MIN_RATE after its first minute, or longer than MAX_UPLOAD_SECONDS;
  for DEAD_SECONDS, a connect code whose link just would not start.
Limits per address count an IPv6 address by its /64 (one customer's whole network).
A refused request's body is not read: at most DRAIN_BYTES are taken so the answer can be read,
then the connection is closed. Reads time out after READ_TIMEOUT seconds of silence.
It only ever sends to the NAS named in the request, and only to Immich's upload and search.
Tickets and sign-ins are never logged; a NAS is named in the log by a short hash.

Links to NASes are dumbpipe processes (`dumbpipe connect-tcp`), one per NAS, kept while in use
and closed after IDLE_SECONDS, or at once when a connection through them fails. For tests, TEST_TARGET=host:port sends every ticket there instead.
Python standard library plus the dumbpipe binary.
"""
import collections, hashlib, http.client, ipaddress, json, os, re, socket, subprocess, tempfile, threading, time, urllib.parse, uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
DUMBPIPE = os.environ.get("DUMBPIPE", "dumbpipe")
TEST_TARGET = os.environ.get("TEST_TARGET", "")
LIMIT = int(os.environ.get("LIMIT_BYTES", str(20 * 1024**3)))  # 20 GB a file
LIMIT_PER_ADDRESS = int(os.environ.get("LIMIT_PER_ADDRESS", "8"))
LIMIT_PER_NAS = int(os.environ.get("LIMIT_PER_NAS", "6"))
MAX_PIPES = int(os.environ.get("MAX_PIPES", "300"))
IDLE_SECONDS = int(os.environ.get("IDLE_SECONDS", "600"))
NEW_PIPES_PER_MINUTE = int(os.environ.get("NEW_PIPES_PER_MINUTE", "10"))
MAX_THREADS = int(os.environ.get("MAX_THREADS", "200"))
READ_TIMEOUT = int(os.environ.get("READ_TIMEOUT", "120"))
# An upload may take at most this long in all, and after its first minute must average at least
# MIN_RATE bytes a second: a trickle cannot hold a slot for hours.
MAX_UPLOAD_SECONDS = int(os.environ.get("MAX_UPLOAD_SECONDS", str(4 * 3600)))
MIN_RATE = int(os.environ.get("MIN_RATE", str(16 * 1024)))
RATE_GRACE = int(os.environ.get("RATE_GRACE", "60"))
# A connect code whose link would not start is refused at once for this long.
DEAD_SECONDS = int(os.environ.get("DEAD_SECONDS", "180"))
DRAIN_BYTES = 64 * 1024
BIND = os.environ.get("BIND", "127.0.0.1")  # behind Caddy; nothing else should reach it
CHUNK = 1024 * 1024
TICKET = re.compile(r"^endpoint[a-z2-7]{40,2000}$")  # iroh's base32 endpoint tickets
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})$")  # ISO 8601
TICKET_ANYWHERE = re.compile(r"endpoint[a-z2-7]{20,}")
SAFE_NAME = re.compile(r'["\\\x00-\x1f\x7f]')  # nothing that could break the multipart form
SLACK = timedelta(hours=14)  # a copy without a time zone can read hours off


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


def tag(ticket):
    return hashlib.sha256(ticket.encode()).hexdigest()[:8]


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
            self.now[key] -= 1
            if not self.now[key]:
                del self.now[key]


class Pipe:
    """One dumbpipe process dialling one NAS, offered on a local port."""
    def __init__(self, port, proc, said):
        self.port, self.proc, self.said = port, proc, said
        self.used, self.users = time.time(), 0
        self.ready = threading.Event()   # set once the local port answers
        self.failed = False              # set if it never did

    def alive(self):
        return self.proc.poll() is None and not self.failed


class Pipes:
    """One local port per NAS, each a dumbpipe process dialling that NAS's ticket.

    Every upload to a NAS shares its pipe. The first to ask starts it; the others wait on its
    `ready` event, so none is handed a port that does not answer yet. A pipe that dies or through
    which a connection fails is closed at once, so the next upload starts a fresh one."""
    def __init__(self):
        self.open, self.lock = {}, threading.Lock()  # ticket -> Pipe
        self.dead = {}  # ticket -> until when it is refused at once
        self.started = collections.defaultdict(collections.deque)  # address -> start times
        threading.Thread(target=self.sweep, daemon=True).start()

    def take(self, ticket, who=""):
        if TEST_TARGET:
            host, port = TEST_TARGET.rsplit(":", 1)
            return host, int(port)
        mine = False
        with self.lock:
            if self.dead.get(ticket, 0) > time.time():
                raise ConnectionError("link to the NAS did not start (lately)")
            pipe = self.open.get(ticket)
            if pipe and not pipe.alive():
                self._drop(ticket)
                pipe = None
            if pipe is None:
                self._allow_new(who)
                self._make_room()
                pipe = self._start(ticket)
                mine = True
            pipe.users += 1
            pipe.used = time.time()
        if mine:
            self._wait_until_up(pipe)
        else:
            pipe.ready.wait(timeout=12)
        if pipe.ready.is_set() and pipe.alive():
            return "127.0.0.1", pipe.port
        self.give_back(ticket)
        said = self.close(ticket, pipe)
        with self.lock:
            self.dead[ticket] = time.time() + DEAD_SECONDS
        raise ConnectionError("link to the NAS did not start" + (f": {said}" if said else ""))

    def _allow_new(self, who):
        now, times = time.time(), self.started[who]
        while times and now - times[0] > 60:
            times.popleft()
        if len(times) >= NEW_PIPES_PER_MINUTE:
            raise OverflowError("too many new NAS links from one address")
        times.append(now)

    def _make_room(self):
        if len(self.open) < MAX_PIPES:
            return
        idle = [(p.used, t) for t, p in self.open.items() if p.users <= 0]
        if not idle:
            raise OverflowError("too many NAS links open")
        _, oldest = min(idle)
        self._stop(self._drop(oldest))

    def _start(self, ticket):
        port = free_port()
        # What the link program says goes to a nameless file (a pipe nobody reads would fill
        # and stop it); only its last line is ever looked at, when the link fails.
        said = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen([DUMBPIPE, "connect-tcp", "--addr", f"127.0.0.1:{port}", ticket],
                                    stdout=subprocess.DEVNULL, stderr=said)
        except OSError as e:
            said.close()
            # The link program is missing or may not be run: this server's fault, said so.
            raise ConnectionError(f"link program did not run ({type(e).__name__})")
        pipe = Pipe(port, proc, said)
        self.open[ticket] = pipe
        return pipe

    def _wait_until_up(self, pipe):
        # dumbpipe listens at once and dials the NAS on the first connection.
        for _ in range(100):
            if pipe.proc.poll() is not None:
                break
            try:
                socket.create_connection(("127.0.0.1", pipe.port), timeout=0.2).close()
                pipe.ready.set()
                return
            except OSError:
                time.sleep(0.1)
        pipe.failed = True
        pipe.ready.set()  # wakes those waiting; they see it failed

    def give_back(self, ticket):
        with self.lock:
            pipe = self.open.get(ticket)
            if pipe:
                pipe.used = time.time()
                pipe.users -= 1

    def broke(self, ticket):
        """A connection through this NAS's pipe failed: close it so the next upload starts anew."""
        self.close(ticket)

    def _drop(self, ticket):
        return self.open.pop(ticket, None)

    def close(self, ticket, only=None):
        """Stops the NAS's pipe (or `only` that pipe, if a newer one has taken its place)."""
        with self.lock:
            pipe = self.open.get(ticket)
            if only is None or pipe is only:
                self.open.pop(ticket, None)
            else:
                pipe = only
        return self._stop(pipe)

    @staticmethod
    def _stop(pipe):
        if not pipe or pipe.said.closed:
            return ""
        pipe.proc.terminate()
        # What the link program said as it stopped, for the log, with any connect code cut out.
        try:
            pipe.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pipe.proc.kill()
        try:
            size = pipe.said.seek(0, 2)
            pipe.said.seek(max(0, size - 2000))
            last = pipe.said.read().decode("utf-8", "replace").strip().splitlines()[-1:]
            return TICKET_ANYWHERE.sub("<code>", last[0])[:200] if last else ""
        except (OSError, ValueError):
            return ""
        finally:
            pipe.said.close()

    def sweep(self):
        while True:
            time.sleep(30)
            with self.lock:
                now = time.time()
                gone = [t for t, p in self.open.items()
                        if (p.users <= 0 and now - p.used > IDLE_SECONDS) or not p.alive()]
                pipes = [self.open.pop(t) for t in gone]
                for who in [w for w, q in self.started.items() if not q or now - q[-1] > 60]:
                    del self.started[who]
                for t in [t for t, until in self.dead.items() if until <= now]:
                    del self.dead[t]
            for p in pipes:
                self._stop(p)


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

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nx-relay-result: relay-busy\r\n"
                                b"Retry-After: 30\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nasphotos-relay/1"
    timeout = READ_TIMEOUT  # a client that stops sending is let go

    def log_message(self, fmt, *args):  # quiet; log() says what matters, without secrets
        pass

    def answer(self, status, body=b"", headers=None, why=""):
        """Every answer says in `x-relay-result` what happened, in a word or two and never with
        anything that names a person, a picture or a server: iOS hands an upload's failure to
        the app as response headers only, so this is how the app learns why."""
        self.send_response(status)
        self.send_header("x-relay-result", why or str(status))
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def address(self):
        # Behind the TLS front (Caddy) the client's address arrives in X-Forwarded-For. The
        # last entry is the one Caddy wrote; any before it came from the client and prove nothing.
        return group(self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
                     or self.client_address[0])

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health"):
            return self.answer(200, b"ok\n", {"Content-Type": "text/plain"})
        self.answer(404)

    def do_OPTIONS(self):
        self.answer(501, why="no-resumable-uploads")

    def do_PUT(self):
        self.answer(405)

    do_DELETE = do_PATCH = do_PUT

    def body_chunks(self, piece=CHUNK):
        """The request body as it arrives, whether sent with a length or in chunks."""
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size < 0:
                    raise ConnectionError("negative chunk size")
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return
                left = size
                while left:
                    part = self.rfile.read1(min(piece, left))  # what has arrived, up to a piece
                    if not part:
                        raise ConnectionError("body ended early")
                    left -= len(part)
                    yield part
                self.rfile.readline()
        else:
            left = int(self.headers.get("Content-Length", "0"))
            while left:
                part = self.rfile.read1(min(piece, left))  # what has arrived, up to a piece
                if not part:
                    raise ConnectionError("body ended early")
                left -= len(part)
                yield part

    def refuse(self):
        """Before a refusal: read at most DRAIN_BYTES of the body (so a small request's sender
        is ready to read the answer), never the rest, and close the connection after."""
        self.close_connection = True
        try:
            self.connection.settimeout(0.5)  # only what has already arrived, near enough
            got = 0
            for part in self.body_chunks(piece=16 * 1024):
                got += len(part)
                if got >= DRAIN_BYTES:
                    break
        except (ConnectionError, ValueError, OSError):
            pass

    def drain(self):
        """Reads the whole body: only for an upload already accepted (a duplicate)."""
        try:
            for _ in self.body_chunks():
                pass
        except (ConnectionError, ValueError, OSError):
            self.close_connection = True

    def do_POST(self):
        if self.path.split("?")[0].rstrip("/") != "/upload":
            self.refuse()
            return self.answer(404)
        ticket = self.headers.get("x-nas-ticket", "").strip()
        token = self.headers.get("x-immich-token", "")
        if not token:
            self.refuse()
            return self.answer(401, why="no-sign-in")
        if not TICKET.match(ticket):
            self.refuse()
            return self.answer(400, b'{"message":"no NAS named"}', {"Content-Type": "application/json"}, why="no-connect-code")
        length = self.headers.get("Content-Length")
        if length is not None and not length.isdigit():
            self.close_connection = True
            return self.answer(400, b'{"message":"bad length"}', {"Content-Type": "application/json"}, why="bad-length")
        if length and int(length) > LIMIT:
            self.close_connection = True
            return self.answer(413, why="too-large")
        who, nas = self.address(), tag(ticket)
        if not BY_ADDRESS.enter(who):
            self.refuse()
            return self.answer(429, headers={"Retry-After": "30"}, why="busy-address")
        if not BY_NAS.enter(ticket):
            BY_ADDRESS.leave(who)
            self.refuse()
            return self.answer(429, headers={"Retry-After": "30"}, why="busy-nas")
        try:
            self.relay(ticket, nas, token)
        except Exception as e:  # never a dropped connection with no word why
            log("nas", nas, "relay fault:", type(e).__name__)
            self.close_connection = True
            try:
                self.answer(500, why=f"relay-fault-{type(e).__name__}")
            except OSError:
                pass
        finally:
            BY_NAS.leave(ticket)
            BY_ADDRESS.leave(who)

    def relay(self, ticket, nas, token):
        auth = {"x-api-key": token} if self.headers.get("x-immich-auth") == "key" else {"Authorization": "Bearer " + token}
        name = self.headers.get("x-filename", "")
        if self.headers.get("x-filename-encoding", "").lower() == "percent":
            name = urllib.parse.unquote(name, errors="replace")
        name = SAFE_NAME.sub("", os.path.basename(name)) or "upload"
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        created = self.headers.get("x-created", "")
        created = created if STAMP.match(created) else now
        modified = self.headers.get("x-modified", "")
        modified = modified if STAMP.match(modified) else created
        favorite = "true" if self.headers.get("x-favorite") == "1" else "false"
        try:
            host, port = PIPES.take(ticket, self.address())
        except (OverflowError, ConnectionError) as e:
            log("nas", nas, "not reachable:", e)
            self.refuse()
            why = ("relay-cannot-run-link" if "did not run" in str(e) else
                   "relay-busy" if isinstance(e, OverflowError) else "link-did-not-start")
            return self.answer(503, headers={"Retry-After": "60"}, why=why)
        try:
            # Matching by name and moment is only for an unedited picture's own file; the
            # phone says so. An edit, the original under it and a Live movie share a name and
            # a moment with each other, so they go to the photo server, whose checksum is exact.
            wants_match = self.headers.get("x-match", "").lower() == "name-time"
            try:
                same = same_item(host, port, auth, name, created) if wants_match else None
            except LinkDown:
                # The link answered nothing: no point taking the body. The pipe goes.
                PIPES.broke(ticket)
                log("nas", nas, "not reachable through its link")
                self.refuse()
                return self.answer(503, headers={"Retry-After": "60"}, why="nas-unreachable")
            if same:
                self.drain()
                log("nas", nas, "already has it")
                return self.answer(201, json.dumps({"id": same, "status": "duplicate"}).encode(),
                                   {"Content-Type": "application/json", "x-immich-asset-id": same,
                                    "x-immich-status": "duplicate"}, why="already-there")
            status, reply, pipe_dead = self.stream(host, port, auth, name, created, modified, favorite)
        finally:
            PIPES.give_back(ticket)
        # Only a link that cannot be reached at all is closed: the other uploads to the same NAS
        # share it (Fable 8 Dec, 1.7: one stalled phone closed it under five healthy uploads).
        if pipe_dead:
            PIPES.broke(ticket)
        if status in (200, 201):
            data = json.loads(reply or b"{}")
            log("nas", nas, "took one:", data.get("status"))
            return self.answer(201, reply, {"Content-Type": "application/json",
                                             "x-immich-asset-id": data.get("id", ""),
                                             "x-immich-status": data.get("status", "")}, why="sent")
        log("nas", nas, "refused one:", status)
        # 401/403 tell iOS the sign-in is wrong; anything else is worth a retry later.
        why = {503: "nas-unreachable", 413: "too-large", 408: "too-slow", 502: "nas-broke-off"}.get(status, f"photo-server-{status}")
        if status == 400 and not reply:
            why = "upload-broke-off"
        extra = {"Content-Type": "application/json"}
        if status == 503:
            extra["Retry-After"] = "60"
        self.answer(status if status in (400, 401, 403, 408, 413, 503) else 502, reply or b"", extra, why=why)

    def stream(self, host, port, auth, name, created, modified, favorite):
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
        sent = [0]
        broke = [None]
        began = time.time()

        def body():
            yield head
            try:
                for part in self.body_chunks():
                    sent[0] += len(part)
                    if sent[0] > LIMIT:
                        broke[0] = 413
                        return
                    took = time.time() - began
                    if took > MAX_UPLOAD_SECONDS or (took > RATE_GRACE and sent[0] / took < MIN_RATE):
                        broke[0] = 408
                        return
                    yield part
            except (ConnectionError, ValueError, OSError):
                # The phone stopped sending (a read timeout is an OSError): its upload ends; the
                # link to the NAS is not at fault.
                broke[0] = 400
                return
            yield tail

        headers = dict(auth)
        headers.update({"Content-Type": f"multipart/form-data; boundary={boundary}", "Accept": "application/json"})
        length = self.headers.get("Content-Length")
        chunked = length is None
        if not chunked:
            headers["Content-Length"] = str(len(head) + int(length) + len(tail))
        conn = http.client.HTTPConnection(host, port, timeout=600)
        try:
            try:
                conn.connect()
            except OSError as e:
                # The link's own port does not answer: the link is dead.
                self.close_connection = True
                log("link to the NAS is down:", type(e).__name__)
                return 503, json.dumps({"message": "photo server not reachable"}).encode(), True
            try:
                conn.request("POST", "/api/assets", body=body(), headers=headers, encode_chunked=chunked)
                if broke[0]:
                    self.close_connection = True
                    return broke[0], b"", False
                resp = conn.getresponse()
                return resp.status, resp.read(), False
            except OSError as e:
                if broke[0]:
                    self.close_connection = True
                    return broke[0], b"", False
                # The NAS's side broke off mid-upload; the link stays for the others.
                self.close_connection = True
                log("upload to the NAS broke off:", type(e).__name__)
                return 502, json.dumps({"message": "photo server broke off"}).encode(), False
        finally:
            conn.close()


class LinkDown(Exception):
    """The link to a NAS answered nothing at all."""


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


def same_item(host, port, auth, name, created):
    """The id of an item the NAS already holds as the same picture, or None. Raises LinkDown
    when the link answers nothing (rather than taking that for "not there")."""
    try:
        when = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    kind = "VIDEO" if os.path.splitext(name)[1].lower() in (".mov", ".mp4", ".m4v", ".avi", ".3gp") else "IMAGE"
    stamp = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    ask = {"originalFileName": name, "type": kind, "takenAfter": stamp(when - SLACK),
           "takenBefore": stamp(when + SLACK), "withDeleted": False, "page": 1, "size": 50}
    conn = http.client.HTTPConnection(host, port, timeout=30)
    try:
        conn.connect()
    except OSError:
        conn.close()
        raise LinkDown()
    try:
        headers = dict(auth)
        headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        conn.request("POST", "/api/search/metadata", body=json.dumps(ask), headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        if resp.status != 200:
            return None
        items = json.loads(data).get("assets", {}).get("items", [])
    except (OSError, ValueError):
        return None
    finally:
        conn.close()
    best = None
    for item in items:
        if (item.get("originalFileName") or "").lower() != name.lower() or item.get("isTrashed"):
            continue
        try:
            at = datetime.fromisoformat(item["fileCreatedAt"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        off = abs((at - when).total_seconds())
        # The same moment (two seconds either way), or that moment read in another time zone:
        # a whole number of quarter-hours off. Any other picture with this name is another one.
        drift = off % 900
        if off <= SLACK.total_seconds() and min(drift, 900 - drift) <= 2 and (best is None or off < best[1]):
            best = (item["id"], off)
    return best[0] if best else None


if __name__ == "__main__":
    log(f"listening on {BIND}:{PORT}" + (f", test target {TEST_TARGET}" if TEST_TARGET else ""))
    Server((BIND, PORT), Handler).serve_forever()
