#!/usr/bin/env python3
"""Tests the relay against a stand-in Immich (no NAS, no dumbpipe): TEST_TARGET points every
ticket at the stand-in. Run: python3 relay/test_relay.py"""
import email.parser, email.policy, http.client, json, os, socket, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TICKET = "endpoint" + "a" * 60
KNOWN = ("IMG_0001.HEIC", "2025-06-01T12:00:00.000Z")  # already on the stand-in as a folder copy
received = []


class Immich(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = b""
            while True:
                size = int(self.rfile.readline().strip() or b"0", 16)
                if not size:
                    self.rfile.readline()
                    return out
                out += self.rfile.read(size)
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
        body = self.read_body()
        if self.headers.get("x-api-key") != "good" and self.headers.get("Authorization") != "Bearer good":
            return self.reply(401, {"message": "bad sign-in"})
        if self.path == "/api/search/metadata":
            ask = json.loads(body)
            items = []
            if ask.get("originalFileName", "").lower() == KNOWN[0].lower():
                items = [{"id": "folder-copy", "originalFileName": KNOWN[0], "fileCreatedAt": KNOWN[1],
                          "isTrashed": False}]
            return self.reply(200, {"assets": {"items": items, "nextPage": None}})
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
               LIMIT_PER_ADDRESS="2", MAX_THREADS="4", READ_TIMEOUT="2")
    relay = subprocess.Popen([sys.executable, os.path.join(HERE, "relay.py")], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(0.8)
    passed = failed = 0

    def check(name, ok, detail=""):
        nonlocal passed, failed
        passed, failed = passed + ok, failed + (not ok)
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  ({detail})"))

    def send(method="POST", path="/upload", body=b"", headers=None, chunked=False):
        conn = http.client.HTTPConnection("127.0.0.1", 18765, timeout=10)
        h = {"x-nas-ticket": TICKET, "x-immich-token": "good", "x-immich-auth": "key",
             "x-filename": "IMG_0002.HEIC", "x-created": "2025-06-02T08:00:00Z"}
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        if chunked:
            conn.request(method, path, body=iter([body[:5], body[5:]]), headers=h, encode_chunked=True)
        else:
            conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        out = (r.status, dict(r.getheaders()), r.read())
        conn.close()
        return out

    try:
        s, h, _ = send(body=b"photo-bytes-one")
        check("whole body reaches Immich as multipart", s == 201 and received[-1]["data"] == b"photo-bytes-one"
              and received[-1]["name"] == "IMG_0002.HEIC", (s, received[-1:]))
        check("answer carries the asset id", h.get("x-immich-asset-id") == "new-1" and h.get("x-immich-status") == "created", h)
        s, _, _ = send(body=b"photo-bytes-two", chunked=True, headers={"x-filename": "IMG_0003.HEIC"})
        check("chunked body reaches Immich", s == 201 and received[-1]["data"] == b"photo-bytes-two", (s, received[-1:]))
        n = len(received)
        s, h, _ = send(body=b"other bytes of the same picture",
                       headers={"x-filename": "img_0001.heic", "x-created": "2025-06-01T12:00:00Z",
                                "x-match": "name-time"})
        check("a picture the NAS already has is not sent again", s == 201 and len(received) == n
              and h.get("x-immich-status") == "duplicate" and h.get("x-immich-asset-id") == "folder-copy", (s, h))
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
        s, _, _ = send(method="DELETE", path="/upload")
        check("DELETE: 405", s == 405, s)
        s, _, _ = send(body=b"x", headers={"Content-Length": str(30 * 1024**3)})
        check("a declared size over the limit: 413", s == 413, s)
        s, _, _ = send(body=b"x", headers={"Content-Length": "-5"})
        check("a malformed length: 400", s == 400, s)
        s, _, _ = send(body=b"odd-name", headers={"x-filename": 'a"b\\c.jpg', "x-created": "yesterday"})
        check("a filename is cleaned and a bad date is replaced", s == 201 and received[-1]["name"] == "abc.jpg"
              and received[-1]["created"] != "yesterday", received[-1:])

        s, _, _ = send(body=b"named", headers={"x-filename": "Caf%C3%A9%20%E6%9D%B1%E4%BA%AC.HEIC",
                                               "x-filename-encoding": "percent"})
        check("a percent-encoded name arrives whole", s == 201 and received[-1]["name"] == "Café 東京.HEIC", received[-1:])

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
              reply.startswith(b"HTTP/1.1 401") and b"Connection: close" in reply and time.time() - t0 < 1.5, (reply, time.time() - t0))
        c.close()

        # Every thread held by a silent client: the next is told the relay is busy, then
        # silent clients are let go after READ_TIMEOUT and service comes back.
        idle = [raw(b"") for _ in range(4)]
        time.sleep(0.3)
        c = raw(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        reply = c.recv(4096)
        check("past the thread cap: 503 relay-busy", reply.startswith(b"HTTP/1.1 503") and b"relay-busy" in reply, reply[:80])
        c.close()
        time.sleep(2.6)
        s, _, _ = send(method="GET", path="/health")
        check("silent clients are let go, service comes back", s == 200, s)
        for c in idle:
            c.close()
        print(f"{passed} of {passed + failed} passed")
    finally:
        relay.terminate()
        log = relay.communicate()[0]
        secret_seen = TICKET in log or "good" in log.split()
        print("log mentions a ticket or sign-in:", secret_seen)
        names_seen = "IMG_000" in log or "img_0001" in log
        print("log mentions a file name:", names_seen)
        if secret_seen or names_seen:
            failed += 1
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
