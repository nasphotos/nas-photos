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
Answer: 201 with x-immich-asset-id and x-immich-status ("created" or "duplicate"), or an error.

Before sending, the relay asks the NAS whether it already holds the same picture as another
file (same name, same kind, taken at the same moment: a copy in a NAS folder) and, if so,
answers "duplicate" without sending the file.

What it refuses, so it cannot be used for anything but this:
  anything but POST /upload, GET /health and OPTIONS (501: no resumable uploads, which Apple
  names as the answer for a server without them, so iOS sends whole files);
  a missing sign-in or a ticket that is not an iroh endpoint ticket;
  more uploads at once than LIMIT_PER_ADDRESS from one address or LIMIT_PER_NAS to one NAS;
  more than MAX_PIPES NAS links open at once.
It only ever sends to the NAS named in the request, and only to Immich's upload and search.
Tickets and sign-ins are never logged; a NAS is named in the log by a short hash.

Links to NASes are dumbpipe processes (`dumbpipe connect-tcp`), one per NAS, kept while in use
and closed after IDLE_SECONDS. For tests, TEST_TARGET=host:port sends every ticket there instead.
Python standard library plus the dumbpipe binary.
"""
import hashlib, http.client, json, os, re, socket, subprocess, tempfile, threading, time, uuid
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


class Pipes:
    """One local port per NAS, each a dumbpipe process dialling that NAS's ticket."""
    def __init__(self):
        self.open, self.lock = {}, threading.Lock()  # ticket -> [port, process, last used, users]
        threading.Thread(target=self.sweep, daemon=True).start()

    def take(self, ticket):
        if TEST_TARGET:
            host, port = TEST_TARGET.rsplit(":", 1)
            return host, int(port)
        with self.lock:
            entry = self.open.get(ticket)
            if entry and entry[1].poll() is None:
                entry[2] = time.time()
                entry[3] += 1
                return "127.0.0.1", entry[0]
            if len(self.open) >= MAX_PIPES:
                raise OverflowError("too many NAS links open")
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
            self.open[ticket] = [port, proc, time.time(), 1, said]
        # dumbpipe listens at once and dials the NAS on the first connection.
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                return "127.0.0.1", port
            except OSError:
                time.sleep(0.1)
        said = self.close(ticket)
        raise ConnectionError("link to the NAS did not start" + (f": {said}" if said else ""))

    def give_back(self, ticket):
        with self.lock:
            if ticket in self.open:
                self.open[ticket][2] = time.time()
                self.open[ticket][3] -= 1

    def close(self, ticket):
        with self.lock:
            entry = self.open.pop(ticket, None)
        if not entry:
            return ""
        entry[1].terminate()
        # What the link program said as it stopped, for the log, with any connect code cut out.
        try:
            entry[1].wait(timeout=3)
        except subprocess.TimeoutExpired:
            entry[1].kill()
        try:
            size = entry[4].seek(0, 2)
            entry[4].seek(max(0, size - 2000))
            last = entry[4].read().decode("utf-8", "replace").strip().splitlines()[-1:]
            return TICKET_ANYWHERE.sub("<code>", last[0])[:200] if last else ""
        except (OSError, ValueError):
            return ""
        finally:
            entry[4].close()

    def sweep(self):
        while True:
            time.sleep(30)
            with self.lock:
                idle = [t for t, e in self.open.items()
                        if e[3] <= 0 and time.time() - e[2] > IDLE_SECONDS or e[1].poll() is not None]
            for t in idle:
                self.close(t)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PIPES = Pipes()
BY_ADDRESS = Gate(LIMIT_PER_ADDRESS)
BY_NAS = Gate(LIMIT_PER_NAS)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nasphotos-relay/1"

    def log_message(self, fmt, *args):  # quiet; log() says what matters, without secrets
        pass

    def answer(self, status, body=b"", headers=None, why=""):
        """Every answer says in `x-relay-result` what happened, in a word or two and never with
        anything that names a person, a picture or a server: iOS hands an upload's failure to
        the app as response headers only, so this is how the app learns why."""
        self.send_response(status)
        self.send_header("x-relay-result", why or str(status))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def address(self):
        # Behind the TLS front (Caddy) the client's address arrives in X-Forwarded-For.
        return (self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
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

    def body_chunks(self):
        """The request body as it arrives, whether sent with a length or in chunks."""
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return
                left = size
                while left:
                    part = self.rfile.read(min(CHUNK, left))
                    if not part:
                        raise ConnectionError("body ended early")
                    left -= len(part)
                    yield part
                self.rfile.readline()
        else:
            left = int(self.headers.get("Content-Length", "0"))
            while left:
                part = self.rfile.read(min(CHUNK, left))
                if not part:
                    raise ConnectionError("body ended early")
                left -= len(part)
                yield part

    def drain(self):
        try:
            for _ in self.body_chunks():
                pass
        except (ConnectionError, ValueError):
            self.close_connection = True

    def do_POST(self):
        if self.path.split("?")[0].rstrip("/") != "/upload":
            self.drain()
            return self.answer(404)
        ticket = self.headers.get("x-nas-ticket", "").strip()
        token = self.headers.get("x-immich-token", "")
        if not token:
            self.drain()
            return self.answer(401, why="no-sign-in")
        if not TICKET.match(ticket):
            self.drain()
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
            self.drain()
            return self.answer(429, headers={"Retry-After": "30"}, why="busy-address")
        if not BY_NAS.enter(ticket):
            BY_ADDRESS.leave(who)
            self.drain()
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
        name = SAFE_NAME.sub("", os.path.basename(self.headers.get("x-filename", ""))) or "upload"
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        created = self.headers.get("x-created", "")
        created = created if STAMP.match(created) else now
        modified = self.headers.get("x-modified", "")
        modified = modified if STAMP.match(modified) else created
        favorite = "true" if self.headers.get("x-favorite") == "1" else "false"
        try:
            host, port = PIPES.take(ticket)
        except (OverflowError, ConnectionError) as e:
            log("nas", nas, "not reachable:", e)
            self.drain()
            why = "relay-cannot-run-link" if "did not run" in str(e) else "link-did-not-start"
            return self.answer(503, headers={"Retry-After": "60"}, why=why)
        try:
            same = same_item(host, port, auth, name, created)
            if same:
                self.drain()
                log("nas", nas, "already has it")
                return self.answer(201, json.dumps({"id": same, "status": "duplicate"}).encode(),
                                   {"Content-Type": "application/json", "x-immich-asset-id": same,
                                    "x-immich-status": "duplicate"}, why="already-there")
            status, reply = self.stream(host, port, auth, name, created, modified, favorite)
        finally:
            PIPES.give_back(ticket)
        if status in (200, 201):
            data = json.loads(reply or b"{}")
            log("nas", nas, "took one:", data.get("status"))
            return self.answer(201, reply, {"Content-Type": "application/json",
                                             "x-immich-asset-id": data.get("id", ""),
                                             "x-immich-status": data.get("status", "")}, why="sent")
        log("nas", nas, "refused one:", status)
        # 401/403 tell iOS the sign-in is wrong; anything else is worth a retry later.
        why = {503: "nas-unreachable", 413: "too-large"}.get(status, f"photo-server-{status}")
        if status == 400 and not reply:
            why = "upload-broke-off"
        self.answer(status if status in (400, 401, 403, 413) else 502, reply or b"",
                    {"Content-Type": "application/json"}, why=why)

    def stream(self, host, port, auth, name, created, modified, favorite):
        """Sends the body on to Immich as it arrives, wrapped in Immich's multipart form."""
        boundary = "nasphotos-" + uuid.uuid4().hex

        def field(key, value):
            return f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        head = b"".join([field("fileCreatedAt", created), field("fileModifiedAt", modified),
                         field("isFavorite", favorite), field("filename", name)])
        head += (f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="{name}"\r\n'
                 "Content-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        sent = [0]
        broke = [None]

        def body():
            yield head
            try:
                for part in self.body_chunks():
                    sent[0] += len(part)
                    if sent[0] > LIMIT:
                        broke[0] = 413
                        return
                    yield part
            except (ConnectionError, ValueError):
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
            conn.request("POST", "/api/assets", body=body(), headers=headers, encode_chunked=chunked)
            if broke[0]:
                self.close_connection = True
                return broke[0], b""
            resp = conn.getresponse()
            return resp.status, resp.read()
        except OSError as e:
            self.close_connection = True
            log("upload to the NAS broke off:", type(e).__name__)
            return 503, json.dumps({"message": "photo server not reachable"}).encode()
        finally:
            conn.close()


def same_item(host, port, auth, name, created):
    """The id of an item the NAS already holds as the same picture, or None."""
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
    log(f"listening on {PORT}" + (f", test target {TEST_TARGET}" if TEST_TARGET else ""))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
