#!/usr/bin/env python3
"""Tests the relay against a stand-in Immich (no NAS, no dumbpipe): TEST_TARGET points every
ticket at the stand-in. Covers happy paths plus protocol, security, framing, OOM, rate-limit,
early-401, header-injection, OpenAPI search-shape, and log-hygiene invariants.
Run: python3 relay/test_relay.py"""
import base64, email.parser, email.policy, hashlib, http.client, json, os, socket, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TICKET = "endpoint" + "a" * 60
SECRET_TOKEN = "secret-upload-key-9f8e7d6c"
KNOWN = ("IMG_0001.HEIC", "2025-06-01T12:00:00.000Z")  # already on the stand-in as a folder copy
KNOWN_BODY = b"the very bytes of the same picture"
ME, PARTNER = "user-me", "user-partner"


def asset(id, owner=ME, size=len(KNOWN_BODY), name=KNOWN[0], at=KNOWN[1], library="folder-1", **more):
    """An asset as Immich 3.4.2's search answers it with withExif (the fields the relay reads)."""
    path_sha1 = base64.b64encode(hashlib.sha1(id.encode()).digest()).decode()
    return {"id": id, "ownerId": owner, "libraryId": library, "originalFileName": name, "fileCreatedAt": at,
            "type": "IMAGE", "checksum": path_sha1, "isTrashed": False, "isOffline": False,
            "visibility": "timeline", "livePhotoVideoId": None, "exifInfo": {"fileSizeInByte": size}, **more}


library = [asset("folder-copy")]  # what the caller's search answers: their own and partners' assets
behave = set()                    # how the stand-in misbehaves, by word
asked = []                        # paths of the questions put to it
received = []
slow_gate = threading.Event()


class Immich(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = b""
            while True:
                line = self.rfile.readline()
                if not line:
                    raise ConnectionError("truncated upstream chunked body")
                size = int(line.split(b";", 1)[0].strip(), 16)
                if not size:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return out
                part = self.rfile.read(size)
                if len(part) != size:
                    raise ConnectionError("truncated upstream chunk")
                out += part
                self.rfile.readline()
        return self.rfile.read(int(self.headers.get("Content-Length", "0")))

    def reply(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        # Early-401 test: reject immediately WITHOUT reading the body, then close socket.
        if self.headers.get("x-api-key") == "early401":
            self.close_connection = True
            self.reply(401, {"message": "revoked"})
            return
        body = self.read_body()
        if self.headers.get("x-api-key") == "huge-reply":
            big = b"{" + b"x" * (128 * 1024) + b"}"
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(big)))
            self.end_headers()
            self.wfile.write(big)
            return
        if self.headers.get("x-api-key") == "inject-header":
            return self.reply(201, {"id": "abc\r\nX-Injected: evil", "status": "created"})
        if self.headers.get("x-api-key") == "bad-json":
            data = b"<html>not json</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.headers.get("x-api-key") == "bad-status":
            self.close_connection = True
            self.wfile.write(b"NOT_HTTP/0.0 GARBAGE\r\n\r\n")
            self.wfile.flush()
            return
        if self.headers.get("x-api-key") == "trickle-reply":
            self.close_connection = True
            self.wfile.write(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: 4000\r\n\r\n")
            self.wfile.flush()
            for _ in range(30):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    break
                time.sleep(0.15)
            return
        if self.headers.get("x-api-key") == "hold-slot":
            slow_gate.wait(timeout=5)
            return self.reply(201, {"id": "slow-ok", "status": "created"})
        if self.headers.get("x-api-key") != SECRET_TOKEN and self.headers.get("Authorization") != "Bearer " + SECRET_TOKEN:
            return self.reply(401, {"message": "bad sign-in"})
        if self.path == "/api/search/metadata":
            asked.append(self.path)
            if "slow" in behave:
                time.sleep(0.8)
            if "search-500" in behave:
                return self.reply(500, {"message": "no"})
            ask = json.loads(body)
            # The v3.2+ `filter` form. An older server drops it unread and answers with everything.
            items = library
            if "old-server" not in behave:
                filt = ask.get("filter") or {}
                like = ((filt.get("originalFileName") or {}).get("like") or "").lower()
                size = (filt.get("fileSizeInBytes") or {}).get("eq")
                items = [i for i in items if like in i["originalFileName"].lower()
                         and (size is None or (i.get("exifInfo") or {}).get("fileSizeInByte") == size)]
            if not ask.get("withExif"):
                items = [{k: v for k, v in i.items() if k != "exifInfo"} for i in items]
            return self.reply(200, {"assets": {"items": items, "nextPage": None}})
        if self.path == "/api/assets/bulk-upload-check":
            # As Immich: only the caller's own assets are looked at (getByChecksums by ownerId).
            asked.append(self.path)
            if "slow" in behave:
                time.sleep(0.8)
            for status in (401, 403, 500):
                if f"check-{status}" in behave:
                    return self.reply(status, {"message": "no"})
            if "check-odd" in behave:
                return self.reply(200, {"results": [None, 7, {"id": ["x"]}, {"id": "folder-copy", "action": "reject"}]})
            mine = {i["checksum"]: i for i in library if i["ownerId"] == ME}
            out = []
            for one in json.loads(body)["assets"]:
                have = mine.get(one["checksum"])
                out.append({"id": one["id"], "action": "reject", "reason": "duplicate", "assetId": have["id"],
                            "isTrashed": have.get("isTrashed", False)} if have else {"id": one["id"], "action": "accept"})
            for one in out:
                if "check-accept" in behave:
                    one["action"] = "accept"
                if "check-reason" in behave:
                    one["reason"] = "unsupported-format"
                if "check-trashed" in behave:  # trashed between the two questions
                    one["isTrashed"] = True
                if "check-no-state" in behave:
                    one.pop("isTrashed", None)
            return self.reply(200, {"results": out})
        if self.path == "/api/assets":
            msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(
                b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
            parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()}
            received.append({"name": parts["filename"].get_payload(decode=True).decode("utf-8").strip(),
                             "created": parts["fileCreatedAt"].get_content().strip(),
                             "data": parts["assetData"].get_payload(decode=True)})
            return self.reply(201, {"id": f"new-{len(received)}", "status": "created"})
        self.reply(404, {})


def main():
    immich = ThreadingHTTPServer(("127.0.0.1", 0), Immich)
    threading.Thread(target=immich.serve_forever, daemon=True).start()
    env = dict(os.environ, PORT="18765", TEST_TARGET=f"127.0.0.1:{immich.server_address[1]}",
               LIMIT_PER_ADDRESS="2", LIMIT_PER_NAS="1", MAX_THREADS="4", READ_TIMEOUT="2",
               CHUNK_LINE_TIMEOUT="1", UPSTREAM_REPLY_TIMEOUT="1.2", REFUSE_TIMEOUT="0.5",
               LIMIT_BYTES="65536")
    relay = subprocess.Popen([sys.executable, os.path.join(HERE, "relay.py")], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    with socket.socket() as dead:
        dead.bind(("127.0.0.1", 0))
        closed = dead.getsockname()[1]
    downed = subprocess.Popen([sys.executable, os.path.join(HERE, "relay.py")],
                              env=dict(env, PORT="18766", TEST_TARGET=f"127.0.0.1:{closed}"),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    hasty = subprocess.Popen([sys.executable, os.path.join(HERE, "relay.py")],
                             env=dict(env, PORT="18767", RATE_GRACE="1", MIN_RATE="100000", LIMIT_BYTES="200000"),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.8)
    passed = failed = 0

    def check(name, ok, detail=""):
        nonlocal passed, failed
        passed, failed = passed + bool(ok), failed + (not ok)
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  ({detail})"))

    def send(method="POST", path="/upload", body=b"", headers=None, chunked=False, port=18765, retry_busy=True):
        h = {"x-nas-ticket": TICKET, "x-immich-token": SECRET_TOKEN, "x-immich-auth": "key",
             "x-filename": "IMG_0002.HEIC", "x-created": "2025-06-02T08:00:00Z"}
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        attempts = 40 if retry_busy else 1
        out = (0, {}, b"")
        for _ in range(attempts):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            if chunked:
                conn.request(method, path, body=iter([body[:5], body[5:]]), headers=h, encode_chunked=True)
            else:
                conn.request(method, path, body=body, headers=h)
            r = conn.getresponse()
            rh = dict(r.getheaders())
            out = (r.status, rh, r.read())
            conn.close()
            if not retry_busy:
                return out
            # Wait briefly if the previous test's connection/slot is still tearing down (LIMIT_PER_NAS=1, MAX_THREADS=4).
            if r.status == 429 or (r.status == 503 and rh.get("x-relay-result") == "relay-busy"):
                time.sleep(0.05)
                continue
            return out
        return out

    def raw_request(payload, port=18765, timeout=5, shutdown_write=False, retry_busy=True):
        attempts = 40 if retry_busy else 1
        reply = b""
        for _ in range(attempts):
            c = socket.create_connection(("127.0.0.1", port), timeout=timeout)
            c.settimeout(timeout)
            c.sendall(payload)
            if shutdown_write:
                c.shutdown(socket.SHUT_WR)
            reply = b""
            try:
                while b"\r\n\r\n" not in reply:
                    part = c.recv(4096)
                    if not part:
                        break
                    reply += part
            except OSError:
                pass
            c.close()
            if not retry_busy:
                return reply
            if reply.startswith(b"HTTP/1.1 429") or (reply.startswith(b"HTTP/1.1 503") and b"relay-busy" in reply):
                time.sleep(0.05)
                continue
            return reply
        return reply

    try:
        s, h, _ = send(body=b"photo-bytes-one")
        check("whole body reaches Immich as multipart", s == 201 and received[-1]["data"] == b"photo-bytes-one"
              and received[-1]["name"] == "IMG_0002.HEIC", (s, received[-1:]))
        check("answer carries the asset id", h.get("x-immich-asset-id") == "new-1" and h.get("x-immich-status") == "created", h)
        s, _, _ = send(body=b"photo-bytes-two", chunked=True, headers={"x-filename": "IMG_0003.HEIC"})
        check("chunked body reaches Immich", s == 201 and received[-1]["data"] == b"photo-bytes-two", (s, received[-1:]))
        n = len(received)
        dup = {"x-filename": "img_0001.heic", "x-created": "2025-06-01T12:00:00Z", "x-match": "name-time"}
        s, h, _ = send(body=KNOWN_BODY, headers=dup)
        check("own identical folder copy: not sent again", s == 201 and len(received) == n
              and h.get("x-immich-status") == "duplicate" and h.get("x-immich-asset-id") == "folder-copy"
              and h.get("x-relay-result") == "already-there", (s, h))

        # "Already there" lets the phone's copy be removed: only for the caller's own, identical
        # file. In every other case the file must arrive at the NAS.
        def matched(items, how=(), headers=None, body=KNOWN_BODY, chunked=False):
            """The id answered as already there, or None when the file itself reached the NAS."""
            library[:], n = items, len(received)
            behave.update(how)
            del asked[:]
            try:
                for _ in range(20):
                    s, h, _ = send(body=body, headers=dict(dup, **(headers or {})), chunked=chunked)
                    if s != 429:  # the last answer can arrive a moment before its place is free
                        break
                    time.sleep(0.05)
            finally:
                behave.clear()
                library[:] = [asset("folder-copy")]
            if h.get("x-relay-result") == "already-there" and len(received) == n:
                return h.get("x-immich-asset-id")
            whole = s == 201 and len(received) == n + 1 and received[-1]["data"] == body
            return None if whole else f"neither: {s} {h.get('x-relay-result')}"

        def sent(name, *args, **kw):
            got = matched(*args, **kw)
            check(name + ": sent", got is None, got)

        sent("[own] a partner's identical photo", [asset("theirs", PARTNER)])
        got = matched([asset("theirs", PARTNER), asset("mine", at="2025-06-01T14:00:00.000Z")])
        check("[own] a partner's nearer copy does not hide my own", got == "mine", got)
        # One folder, a library of each person's: two rows with one checksum (it is of the path).
        path = {"checksum": "A" * 27 + "="}
        got = matched([asset("theirs", PARTNER, **path), asset("mine", at="2025-06-01T14:00:00.000Z", **path)])
        check("[own] one folder in both libraries: my row is named, not the partner's nearer one", got == "mine", got)
        sent("[own] the same with my row in the trash", [asset("theirs", PARTNER, **path), asset("mine", isTrashed=True, **path)])
        sent("[size] own photo of the same name and moment, another size", [asset("edited", size=len(KNOWN_BODY) + 1)])
        sent("[size] the same from a server that ignores the filter", [asset("edited", size=len(KNOWN_BODY) + 1)], ["old-server"])
        sent("[size] size not read yet (null)", [asset("new", size=None)], ["old-server"])
        sent("[size] no exifInfo in the answer", [asset("new", exifInfo=None)], ["old-server"])
        sent("[size] size as text", [asset("new", size=str(len(KNOWN_BODY)))], ["old-server"])
        sent("[size] a body of unknown length (chunked)", [asset("folder-copy")], chunked=True)
        check("[size] and the NAS is not even asked", asked == [], asked)
        sent("[old] a partner's photo from a server that ignores the filter", [asset("theirs", PARTNER)], ["old-server"])
        sent("[old] another photo from a server that ignores the filter", [asset("other", name="IMG_0002.HEIC")], ["old-server"])
        got = matched([asset("other", name="IMG_0002.HEIC"), asset("folder-copy")], ["old-server"])
        check("[old] but my own copy among them is found", got == "folder-copy", got)
        sent("[error] search fails", [asset("folder-copy")], ["search-500"])
        sent("[error] both questions together outlast the one deadline", [asset("folder-copy")], ["slow"])
        for why in ("check-500", "check-403", "check-401", "check-odd", "check-accept", "check-reason",
                    "check-trashed", "check-no-state"):
            sent(f"[error] whose it is cannot be learned ({why})", [asset("folder-copy")], [why])
        sent("[state] my copy is in the trash", [asset("gone", isTrashed=True)])
        sent("[state] my copy's file is missing from the folder", [asset("gone", isOffline=True)])
        sent("[state] my copy is hidden", [asset("gone", visibility="hidden")])
        for field in ("isTrashed", "isOffline", "visibility", "type", "libraryId", "checksum"):
            bare = asset("bare")
            del bare[field]
            sent(f"[state] the answer leaves out {field}", [bare])
        sent("[state] a video under a photo's name", [asset("odd", type="VIDEO")], ["old-server"])
        sent("[state] another moment", [asset("later", at="2025-06-01T12:00:09.000Z")])
        sent("[state] the phone gave no moment", [asset("folder-copy")], headers={"x-created": "yesterday"})
        sent("[state] an uploaded copy: Immich compares its checksum itself", [asset("uploaded", library=None)])
        live = {"x-live": "1"}
        sent("[live] a Live Photo's still whose movie half is not there", [asset("still")], headers=live)
        got = matched([asset("still", livePhotoVideoId="movie")], headers=live)
        check("[live] with its movie half it is already there", got == "still", got)

        # An edit and the original under it share a name and a moment: both must arrive.
        for data in (b"the edited render", b"the untouched original"):
            s, h, _ = send(body=data, headers={"x-filename": "IMG_0001.HEIC", "x-created": "2025-06-01T12:00:00Z"})
        check("without x-match, two files of one name and moment both arrive",
              s == 201 and [r["data"] for r in received[-2:]] == [b"the edited render", b"the untouched original"],
              (s, received[-2:]))
        s, _, _ = send(body=b"x", headers={"x-immich-token": None})
        check("no sign-in: 401", s == 401, s)
        s, _, _ = send(body=b"x", headers={"x-immich-token": "wrong"})
        check("a wrong sign-in is Immich's refusal, passed on", s == 401, s)
        s, h, _ = send(body=b"x", headers={"x-immich-token": "wrong", "x-match": "name-time"})
        check("wrong sign-in during same_item fails 401 immediately", s == 401 and h.get("x-relay-result") == "photo-server-401", (s, h))
        s, _, _ = send(body=b"x", headers={"x-nas-ticket": "http://10.0.0.1:2283"})
        check("anything but a ticket is refused: 400", s == 400, s)
        s, _, _ = send(body=b"x", headers={"x-nas-ticket": None})
        check("no ticket: 400", s == 400, s)
        s, _, _ = send(path="/api/assets", body=b"x")
        check("other paths are not passed on: 404", s == 404, s)
        s, _, _ = send(method="GET", path="/api/server/version")
        check("GET other than health: 404", s == 404, s)
        s, _, b = send(method="GET", path="/health")
        check("health answers", s == 200 and b == b"ok\n", s)
        s, _, _ = send(method="OPTIONS")
        check("OPTIONS: 501 (no resumable uploads)", s == 501, s)
        s, h, _ = send(method="DELETE", path="/upload")
        check("DELETE: 405 with Connection: close", s == 405 and h.get("Connection") == "close", (s, h))
        s, _, _ = send(body=b"x", headers={"Content-Length": str(30 * 1024**3)})
        check("a declared size over the limit: 413", s == 413, s)
        s, _, _ = send(body=b"x", headers={"Content-Length": "-5"})
        check("a malformed length: 400", s == 400, s)
        s, _, _ = send(body=b"odd-name", headers={"x-filename": 'a"b\\c.jpg', "x-created": "yesterday"})
        check("a filename is cleaned and a bad date is replaced", s == 201 and received[-1]["name"] == "abc.jpg"
              and received[-1]["created"] != "yesterday", received[-1:])
        s, _, _ = send(body=b"dotdot", headers={"x-filename": "..", "x-created": "2025-99-99T99:99:99Z"})
        check("filename '..' becomes 'upload' and impossible date is replaced",
              s == 201 and received[-1]["name"] == "upload" and received[-1]["created"] != "2025-99-99T99:99:99Z", received[-1:])
        s, _, _ = send(body=b"named", headers={"x-filename": "Caf%C3%A9%20%E6%9D%B1%E4%BA%AC.HEIC",
                                               "x-filename-encoding": "percent"})
        check("a percent-encoded name arrives whole", s == 201 and received[-1]["name"] == "Café 東京.HEIC", received[-1:])

        # [B1] CL.TE smuggling, duplicate Content-Length, non-ASCII digits, unsupported TE: all 400.
        base_hdr = (b"POST /upload HTTP/1.1\r\nHost: x\r\nx-nas-ticket: " + TICKET.encode() +
                    b"\r\nx-immich-token: " + SECRET_TOKEN.encode() + b"\r\nx-immich-auth: key\r\n")
        r = raw_request(base_hdr + b"Content-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
        check("[B1] CL+TE smuggling rejected: 400 bad-framing",
              r.startswith(b"HTTP/1.1 400") and b"bad-framing" in r and b"Connection: close" in r, r[:160])
        r = raw_request(base_hdr + b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nx")
        check("[B1] duplicate Content-Length rejected: 400",
              r.startswith(b"HTTP/1.1 400") and b"bad-length" in r, r[:160])
        r = raw_request(base_hdr + b"Transfer-Encoding: gzip\r\n\r\n")
        check("[B1] non-chunked Transfer-Encoding rejected: 400",
              r.startswith(b"HTTP/1.1 400") and b"bad-framing" in r, r[:160])
        r = raw_request(base_hdr + "Content-Length: ²\r\n\r\nx".encode("latin-1"))
        check("[S7] non-ASCII superscript digit Content-Length rejected: 400",
              r.startswith(b"HTTP/1.1 400") and b"bad-length" in r, r[:160])

        # [B1 R2] Slow 1-byte trickle into refuse() stops at REFUSE_TIMEOUT (0.5 s), never 7 hours.
        c = socket.create_connection(("127.0.0.1", 18765), timeout=5)
        c.settimeout(3)
        t0 = time.monotonic()
        c.sendall(b"POST /upload HTTP/1.1\r\nHost: x\r\nContent-Length: 65536\r\n\r\n")
        for _ in range(8):
            try:
                c.sendall(b"x")
            except OSError:
                break
            time.sleep(0.12)
        reply = b""
        try:
            while b"\r\n\r\n" not in reply:
                part = c.recv(4096)
                if not part:
                    break
                reply += part
        except OSError:
            pass
        c.close()
        dt = time.monotonic() - t0
        check("[B1 R2] slow trickle in refuse() hits wall-clock cap promptly",
              reply.startswith(b"HTTP/1.1 401") and dt < 1.8, (reply[:80], round(dt, 2)))

        # [B1 R2] Slow 1-byte trickle into chunk header hits CHUNK_LINE_TIMEOUT promptly.
        c = socket.create_connection(("127.0.0.1", 18765), timeout=5)
        c.settimeout(4)
        t0 = time.monotonic()
        c.sendall(base_hdr + b"Transfer-Encoding: chunked\r\n\r\n")
        for _ in range(10):
            try:
                c.sendall(b" ")
            except OSError:
                break
            time.sleep(0.2)
        reply = b""
        try:
            while b"\r\n\r\n" not in reply:
                part = c.recv(4096)
                if not part:
                    break
                reply += part
        except OSError:
            pass
        c.close()
        dt = time.monotonic() - t0
        check("[B1 R2] slow trickle in chunk header hits wall-clock cap (408)",
              reply.startswith(b"HTTP/1.1 408") and dt < 2.5, (reply[:80], round(dt, 2)))

        # [B1 R2] Slow 1-byte trickle in upstream response hits read_bounded() wall-clock cap (502).
        t0 = time.monotonic()
        s, h, _ = send(body=b"ok", headers={"x-immich-token": "trickle-reply"})
        dt = time.monotonic() - t0
        check("[B1 R2] slow upstream reply trickle capped by read_bounded(): 502",
              s == 502 and h.get("x-relay-result") == "nas-bad-answer" and dt < 2.8, (s, h, round(dt, 2)))

        # [S4 R2] Malformed upstream HTTP status line -> 502 nas-bad-answer (not 500 relay-fault).
        s, h, _ = send(body=b"ok", headers={"x-immich-token": "bad-status"})
        check("[S4 R2] malformed upstream status line -> 502 nas-bad-answer",
              s == 502 and h.get("x-relay-result") == "nas-bad-answer", (s, h))

        # [B2] Truncated chunked EOF on chunk boundary MUST NOT become 201 Created!
        n_before = len(received)
        r = raw_request(base_hdr + b"Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n", shutdown_write=True)
        check("[B2] truncated chunked EOF rejected (never 201)",
              r.startswith(b"HTTP/1.1 400") and len(received) == n_before, (r[:160], len(received) - n_before))

        # [B5] Oversized chunked body > LIMIT (65536) rejected with 413, and trailer flood rejected 400.
        big_chunk = b"10001\r\n" + b"a" * 65537 + b"\r\n0\r\n\r\n"
        r = raw_request(base_hdr + b"Transfer-Encoding: chunked\r\n\r\n" + big_chunk)
        check("[B5] oversized chunked upload rejected: 413", r.startswith(b"HTTP/1.1 413"), r[:160])
        # The same when the phone asks to match (a chunked body has no known size: sent on, never matched).
        dup_hdr = base_hdr + b"x-filename: IMG_0001.HEIC\r\nx-created: 2025-06-01T12:00:00Z\r\nx-match: name-time\r\n"
        r = raw_request(dup_hdr + b"Transfer-Encoding: chunked\r\n\r\n" + big_chunk)
        check("[B5] oversized chunked upload asking to match rejected: 413", r.startswith(b"HTTP/1.1 413"), r[:160])
        # [S3 R2] Truncated chunked body and trailer flood when asking to match MUST return 400, never 201!
        r = raw_request(dup_hdr + b"Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n", shutdown_write=True)
        check("[S3 R2] truncated chunked duplicate returns 400 upload-broke-off (never 201)",
              r.startswith(b"HTTP/1.1 400") and b"upload-broke-off" in r, r[:160])
        n_before = len(received)
        r = raw_request(dup_hdr + b"Content-Length: %d\r\n\r\n" % len(KNOWN_BODY) + KNOWN_BODY[:9], shutdown_write=True)
        check("a duplicate that breaks off part way returns 400 upload-broke-off (never 201)",
              r.startswith(b"HTTP/1.1 400") and b"upload-broke-off" in r and len(received) == n_before, r[:160])
        # Trailer flood (> 32 trailers) rejected.
        trailers = b"0\r\n" + (b"X-T: 1\r\n" * 40) + b"\r\n"
        r = raw_request(base_hdr + b"Transfer-Encoding: chunked\r\n\r\n" + trailers)
        check("[B5] chunked trailer flood rejected: 400", r.startswith(b"HTTP/1.1 400"), r[:160])
        r = raw_request(dup_hdr + b"Transfer-Encoding: chunked\r\n\r\n" + trailers)
        check("[S3 R2] duplicate trailer flood returns 400 upload-broke-off",
              r.startswith(b"HTTP/1.1 400") and b"upload-broke-off" in r, r[:160])

        # [B3] Oversized upstream reply (> MAX_UPLOAD_REPLY_BYTES) returns 502 nas-bad-answer.
        s, h, _ = send(body=b"ok", headers={"x-immich-token": "huge-reply"})
        check("[B3] unbounded upstream reply capped: 502 nas-bad-answer",
              s == 502 and h.get("x-relay-result") == "nas-bad-answer", (s, h))

        # [B4] Upstream CRLF header injection in id returns 502 nas-bad-answer (never injects header).
        s, h, _ = send(body=b"ok", headers={"x-immich-token": "inject-header"})
        check("[B4] upstream header injection blocked: 502 nas-bad-answer",
              s == 502 and h.get("x-relay-result") == "nas-bad-answer" and "X-Injected" not in h, (s, h))

        # [S8] Non-JSON upstream 200 returns 502 nas-bad-answer (not 500 relay-fault).
        s, h, _ = send(body=b"ok", headers={"x-immich-token": "bad-json"})
        check("[S8] non-JSON upstream 200 -> 502 nas-bad-answer",
              s == 502 and h.get("x-relay-result") == "nas-bad-answer", (s, h))

        # [B8] Early 401 on a larger upload is preserved as 401 (not swallowed as 502 nas-broke-off).
        s, h, _ = send(body=b"b" * 32768, headers={"x-immich-token": "early401"})
        check("[B8] early 401 on large upload preserved", s == 401, (s, h))

        # [S10] Rate limits: 429 busy-nas (LIMIT_PER_NAS=1) and 429 busy-address (LIMIT_PER_ADDRESS=2).
        slow_gate.clear()
        t1 = threading.Thread(target=lambda: send(body=b"s", headers={"x-immich-token": "hold-slot"}, retry_busy=False))
        t1.start()
        time.sleep(0.25)
        s_nas, h_nas, _ = send(body=b"s", headers={"x-immich-token": SECRET_TOKEN}, retry_busy=False)
        check("429 busy-nas when LIMIT_PER_NAS exceeded",
              s_nas == 429 and h_nas.get("x-relay-result") == "busy-nas", (s_nas, h_nas))
        other_ticket = "endpoint" + "b" * 60
        t2 = threading.Thread(target=lambda: send(body=b"s", headers={"x-nas-ticket": other_ticket, "x-immich-token": "hold-slot"}, retry_busy=False))
        t2.start()
        time.sleep(0.25)
        third_ticket = "endpoint" + "c" * 60
        s_addr, h_addr, _ = send(body=b"s", headers={"x-nas-ticket": third_ticket}, retry_busy=False)
        check("429 busy-address when LIMIT_PER_ADDRESS exceeded",
              s_addr == 429 and h_addr.get("x-relay-result") == "busy-address", (s_addr, h_addr))
        slow_gate.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

        def raw(head, extra=b""):
            c = socket.create_connection(("127.0.0.1", 18765), timeout=5)
            c.sendall(head + extra)
            return c

        # A refused upload's body is not read: 100 MB declared, 70 KB sent, answer at once.
        c = raw(b"POST /upload HTTP/1.1\r\nHost: x\r\nContent-Length: 104857600\r\n\r\n", b"x" * 70000)
        t0 = time.time()
        reply = b""
        while b"\r\n\r\n" not in reply:
            part = c.recv(4096)
            if not part:
                break
            reply += part
        check("a refused upload is answered without reading its body",
              (reply.startswith(b"HTTP/1.1 413") or reply.startswith(b"HTTP/1.1 401"))
              and b"Connection: close" in reply and time.time() - t0 < 1.5, (reply, time.time() - t0))
        c.close()

        # Every thread held by a silent client: the next is told the relay is busy, then
        # silent clients are let go after READ_TIMEOUT and service comes back.
        idle = [raw(b"") for _ in range(4)]
        time.sleep(0.3)
        c = raw(b"POST /upload HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n")
        reply = c.recv(4096)
        check("past the thread cap: 503 relay-busy", reply.startswith(b"HTTP/1.1 503") and b"relay-busy" in reply, reply[:80])
        c.close()
        time.sleep(2.6)
        s, _, _ = send(method="GET", path="/health")
        check("silent clients are let go, service comes back", s == 200, s)
        for c in idle:
            c.close()

        # A phone that disconnects part way (early EOF): 400 upload-broke-off.
        r = raw_request(base_hdr + b"x-filename: IMG_0009.HEIC\r\nContent-Length: 50000\r\n\r\n" + b"y" * 1000,
                        shutdown_write=True)
        check("a phone that disconnects part way: 400 upload-broke-off",
              r.startswith(b"HTTP/1.1 400") and b"upload-broke-off" in r, r[:120])

        # A phone that stops sending silently past READ_TIMEOUT: 408 too-slow, relay carries on for others.
        c = raw(base_hdr + b"x-filename: IMG_0009.HEIC\r\nContent-Length: 50000\r\n\r\n", b"y" * 1000)
        c.settimeout(6)
        reply = b""
        try:
            while b"\r\n\r\n" not in reply:
                part = c.recv(4096)
                if not part:
                    break
                reply += part
        except OSError:
            pass
        c.close()
        check("a phone that stops sending: 408 too-slow", reply.startswith(b"HTTP/1.1 408") and b"too-slow" in reply, reply[:120])
        s, _, _ = send(body=b"after the stall", headers={"x-filename": "IMG_0010.HEIC"})
        check("uploads after a stalled one go through", s == 201 and received[-1]["data"] == b"after the stall", s)

        # Unit checks on relay helpers & OpenAPI search body validation.
        sys.path.insert(0, HERE)
        import relay as R
        check("one /64 is one address", R.group("2001:db8::1") == R.group("2001:db8::ffff:1")
              and R.group("2001:db8::1") != R.group("2001:db8:0:1::1") and R.group("203.0.113.7") == "203.0.113.7"
              and R.group("::ffff:203.0.113.7") == "203.0.113.7", (R.group("2001:db8::1"), R.group("::ffff:203.0.113.7")))
        check("valid_stamp rejects impossible dates and extreme years",
              R.valid_stamp("2025-06-01T12:00:00Z") and not R.valid_stamp("2025-99-99T99:99:99Z")
              and not R.valid_stamp("0001-01-01T00:00:00Z") and not R.valid_stamp("9999-12-31T23:59:59Z"))
        # Validate same_item() search body uses current Immich v3.4.2 filter schema.
        # In the full private repo (where tools/ exists), fail loudly if the spec is missing.
        body_obj = R.search_body_for_same_item("IMG_0001.HEIC", "2025-06-01T12:00:00Z", 1234)
        in_full_repo = os.path.isdir(os.path.join(ROOT, "tools"))
        spec_path = os.path.join(ROOT, "tools", "immich-openapi-v3.4.2.json")
        if in_full_repo:
            check("[S7 R2] OpenAPI v3.4.2 spec exists", os.path.exists(spec_path), spec_path)
        if os.path.exists(spec_path):
            spec = json.load(open(spec_path))
            sf_props = spec["components"]["schemas"]["SearchFilter"]["properties"]
            order_enum = set(spec["components"]["schemas"]["SearchOrderField"]["enum"])
            ops_ok = True
            for k, val in body_obj["filter"].items():
                if k not in sf_props or not isinstance(val, dict):
                    ops_ok = False
                    break
                ref = sf_props[k].get("$ref", "").split("/")[-1]
                op_schema = spec["components"]["schemas"].get(ref, {}).get("properties", {})
                if not set(val.keys()) <= set(op_schema.keys()):
                    ops_ok = False
                    break
            check("[S11] same_item search body matches OpenAPI 3.4.2 SearchFilter & operators",
                  set(body_obj.keys()) <= {"filter", "size", "orderBy", "cursor", "withExif"}
                  and ops_ok
                  and body_obj["orderBy"]["field"] in order_enum, body_obj)
            schemas = spec["components"]["schemas"]
            check("[own] the ownership check matches OpenAPI 3.4.2 and an upload key may ask it",
                  set(schemas["AssetBulkUploadCheckItem"]["properties"]) == {"id", "checksum"}
                  and {"id", "action", "reason", "assetId", "isTrashed"} <= set(schemas["AssetBulkUploadCheckResult"]["properties"])
                  and spec["paths"]["/assets/bulk-upload-check"]["post"].get("x-immich-permission") == "asset.upload"
                  and spec["paths"]["/search/metadata"]["post"].get("x-immich-permission") == "asset.read",
                  spec["paths"]["/assets/bulk-upload-check"]["post"].get("x-immich-permission"))

        # [S6 R2] Verify relay/cloud-init.yaml matches its single-source files when present.
        if in_full_repo or os.path.exists(os.path.join(ROOT, "relay", "cloud-init.yaml")):
            sync_proc = subprocess.run([sys.executable, os.path.join(ROOT, "server", "build_cloud_init.py"), "--check"],
                                       capture_output=True, text=True)
            check("[S6 R2] relay/cloud-init.yaml is in sync with source files", sync_proc.returncode == 0, sync_proc.stderr.strip())

        # [B2 R3] systemd unit must not combine ProtectHome=true with ReadWritePaths=/home/relay.
        unit_text = open(os.path.join(ROOT, "server", "nasphotos-relay.service"), "r", encoding="utf-8").read()
        check("[B2 R3] systemd unit keeps ProtectHome=true without conflicting ReadWritePaths=/home/relay",
              "ProtectHome=true" in unit_text and "ReadWritePaths=/home/relay" not in unit_text)

        # [S1 R3] Successful replies always send Connection: close so Caddy keep-alive cannot pin workers.
        s, h, _ = send(body=b"close-check")
        check("[S1 R3] 201 reply sets Connection: close",
              s == 201 and h.get("Connection", "").lower() == "close", (s, h.get("Connection")))

        # [N1 R3] Token with control characters rejected with 400 and IPv6 redacted in stderr.
        c = socket.create_connection(("127.0.0.1", 18765), timeout=5)
        c.sendall(b"POST /upload HTTP/1.1\r\nHost: localhost\r\nx-nas-ticket: " + TICKET.encode() +
                  b"\r\nx-immich-token: bad\x7ftoken\r\nContent-Length: 1\r\n\r\nx")
        raw_ctrl = c.recv(4096)
        c.close()
        check("[N1 R3] control chars in x-immich-token rejected with 400 bad-sign-in",
              raw_ctrl.startswith(b"HTTP/1.1 400 ") and b"bad-sign-in" in raw_ctrl, raw_ctrl[:120])
        redacted_v6 = R.redact_stderr("dial failed peer 2001:db8::dead:beef port 443")
        check("[N1 R3] IPv6 address redacted in dumbpipe stderr",
              "2001:db8" not in redacted_v6 and "<redacted>" in redacted_v6, redacted_v6)
        redacted_mapped = R.redact_stderr("dial failed peer [::ffff:203.0.113.7]:51820 (iroh::endpoint::dial)")
        check("[S1 R4] IPv4-mapped IPv6 fully redacted without mangling Rust :: paths",
              "203" not in redacted_mapped and "113" not in redacted_mapped
              and "[<redacted>]:51820" in redacted_mapped and "iroh::endpoint::dial" in redacted_mapped,
              redacted_mapped)

        # [B1 R3] _DeadlineSocket caps upstream status-line trickle and chunked chunk-size trickle.
        def run_trickle_upstream(mode):
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            uport = srv.getsockname()[1]

            def serve_one():
                conn_s, _ = srv.accept()
                try:
                    conn_s.settimeout(2.0)
                    try:
                        conn_s.recv(4096)
                    except OSError:
                        pass
                    if mode == "status":
                        for b in b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}":
                            try:
                                conn_s.sendall(bytes([b]))
                            except OSError:
                                break
                            time.sleep(0.08)
                    else:
                        conn_s.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
                        for b in b"0000000000000002\r\n{}\r\n0\r\n\r\n":
                            try:
                                conn_s.sendall(bytes([b]))
                            except OSError:
                                break
                            time.sleep(0.08)
                finally:
                    conn_s.close()
                    srv.close()

            t = threading.Thread(target=serve_one, daemon=True)
            t.start()
            old_to = R.UPSTREAM_REPLY_TIMEOUT
            R.UPSTREAM_REPLY_TIMEOUT = 0.25
            t0 = time.monotonic()
            timed_out = False
            try:
                hc = http.client.HTTPConnection("127.0.0.1", uport, timeout=2.0)
                hc.connect()
                dl = time.monotonic() + 0.25
                hc.sock = R._DeadlineSocket(hc.sock, dl, 0.25)
                hc.request("POST", "/api/assets", body=b"x")
                try:
                    resp = hc.getresponse()
                    R.read_bounded(resp, 4096, dl)
                except (TimeoutError, socket.timeout, OSError):
                    timed_out = True
                finally:
                    hc.close()
            finally:
                R.UPSTREAM_REPLY_TIMEOUT = old_to
            t.join(timeout=3.0)
            return timed_out, time.monotonic() - t0

        ok_st, dt_st = run_trickle_upstream("status")
        check("[B1 R3] upstream status-line trickle aborted at wall-clock deadline",
              ok_st and dt_st < 1.2, (ok_st, round(dt_st, 2)))
        ok_ch, dt_ch = run_trickle_upstream("chunked")
        check("[B1 R3] upstream chunked chunk-size trickle aborted at wall-clock deadline",
              ok_ch and dt_ch < 1.2, (ok_ch, round(dt_ch, 2)))

        # [N2 R4] _DeadlineSocket.sendall aborts on deadline expiry and on_write rate timeout.
        s_a, s_b = socket.socketpair()
        try:
            ds_expired = R._DeadlineSocket(s_a, time.monotonic() - 0.1, 0.2)
            expired_raised = False
            try:
                ds_expired.sendall(b"hello")
            except TimeoutError:
                expired_raised = True
            check("[N2 R4] _DeadlineSocket.sendall aborts when deadline already expired", expired_raised)

            calls = []
            def fail_rate(n):
                calls.append(n)
                raise TimeoutError("upstream write too slow")
            ds_rate = R._DeadlineSocket(s_a, time.monotonic() + 2.0, 0.2, on_write=fail_rate)
            rate_raised = False
            try:
                ds_rate.sendall(b"hello")
            except TimeoutError:
                rate_raised = True
            check("[N2 R4] _DeadlineSocket.sendall invokes on_write and aborts on TimeoutError",
                  rate_raised and sum(calls) == 5, (rate_raised, calls))
        finally:
            s_a.close()
            s_b.close()

        # [S2] X-Forwarded-For spoofing: non-loopback peer ignores XFF; loopback takes last entry of last header.
        class FakeHandler:
            address = R.Handler.address
            def __init__(self, peer, xffs):
                self.client_address = (peer, 12345)
                class H:
                    def get_all(self, k): return xffs if k == "X-Forwarded-For" else []
                self.headers = H()
        check("[S2] non-loopback peer ignores X-Forwarded-For",
              FakeHandler("203.0.113.9", ["198.51.100.1"]).address() == "203.0.113.9")
        check("[S2] loopback peer reads last entry of last X-Forwarded-For header",
              FakeHandler("127.0.0.1", ["198.51.100.1", "198.51.100.2, 198.51.100.3"]).address() == "198.51.100.3")

        # Security Area 4: PIPES.broke(..., mark_dead=True) puts the ticket into dead cooldown.
        pipes_probe = R.Pipes()
        try:
            k_dead = R.ticket_key(TICKET)
            pipes_probe.broke(k_dead, mark_dead=True)
            check("security: broke(mark_dead=True) puts ticket in dead map",
                  pipes_probe.dead.get(k_dead, 0) > time.monotonic(), pipes_probe.dead)
        finally:
            pipes_probe.close_all()

        # Security Area 4: loopback GET /health still returns 200 even when all MAX_THREADS slots are full.
        old_max = R.MAX_THREADS
        R.MAX_THREADS = 1
        sat_srv = R.Server(("127.0.0.1", 0), R.Handler)
        sat_port = sat_srv.server_address[1]
        sat_srv.slots.acquire(blocking=False)  # exhaust the single worker slot
        sat_t = threading.Thread(target=sat_srv.serve_forever, daemon=True)
        sat_t.start()
        try:
            c_h = socket.create_connection(("127.0.0.1", sat_port), timeout=2)
            c_h.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            resp_h = c_h.recv(512)
            c_h.close()
            c_p = socket.create_connection(("127.0.0.1", sat_port), timeout=2)
            c_p.sendall(b"POST /upload HTTP/1.1\r\nHost: localhost\r\n\r\n")
            resp_p = c_p.recv(512)
            c_p.close()
            check("security: loopback /health returns 200 under MAX_THREADS saturation while POST /upload gets 503",
                  resp_h.startswith(b"HTTP/1.1 200") and b"ok\n" in resp_h and resp_p.startswith(b"HTTP/1.1 503"),
                  (resp_h[:80], resp_p[:80]))
        finally:
            sat_srv.slots.release()
            sat_srv.shutdown()
            sat_srv.server_close()
            R.MAX_THREADS = old_max

        # A NAS whose link answers nothing: told at once, whether asked to match or not.
        t0 = time.time()
        s, h, _ = send(body=b"x", headers={"x-match": "name-time"}, port=18766)
        check("a link that answers nothing: 503 nas-unreachable at once",
              s == 503 and h.get("x-relay-result") == "nas-unreachable" and time.time() - t0 < 2, (s, h.get("x-relay-result"), time.time() - t0))
        s, h, _ = send(body=b"x", port=18766)
        check("and without matching too", s == 503 and h.get("x-relay-result") == "nas-unreachable", (s, h.get("x-relay-result")))

        # A trickle: slower than the least pace after the grace, let go (408 too-slow).
        c = socket.create_connection(("127.0.0.1", 18767), timeout=8)
        c.sendall(base_hdr + b"x-filename: IMG_0011.HEIC\r\nContent-Length: 100000\r\n\r\n")
        for _ in range(8):
            try:
                c.sendall(b"z" * 100)
            except OSError:
                break
            time.sleep(0.4)
        reply = b""
        try:
            while b"\r\n\r\n" not in reply:
                part = c.recv(4096)
                if not part:
                    break
                reply += part
        except OSError:
            pass
        c.close()
        result = reply.split(b"\r\n")[0], b"too-slow" in reply
        check("a trickle is let go: 408 too-slow", result == (b"HTTP/1.1 408 Request Timeout", True), result)
        print(f"{passed} of {passed + failed} passed")
    finally:
        for p in (downed, hasty, relay):
            p.terminate()
        log_out = relay.communicate(timeout=5)[0]
        downed.wait(timeout=5)
        hasty.wait(timeout=5)
        immich.shutdown()
        immich.server_close()
        secret_seen = TICKET in log_out or SECRET_TOKEN in log_out
        print("log mentions a ticket or sign-in:", secret_seen)
        names_seen = "IMG_000" in log_out or "img_0001" in log_out
        print("log mentions a file name:", names_seen)
        if secret_seen or names_seen:
            failed += 1
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
