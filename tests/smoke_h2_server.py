#!/usr/bin/env python3
"""HTTP/2 fixture for tests/smoke.sh: TLS with ALPN, h2 through hyper-h2 (an independent implementation) and
HTTP/1.0 on the same port for a client that does not ask for h2 -- as a real server does it.

  smoke_h2_server.py PORT ROOT CERT KEY PROTOLOG [--alt-svc VALUE]

Serves files under ROOT. Every request is one line in PROTOLOG ("h2 GET /index.html", "h1 POST /submit"), and so is
anything hyper-h2 calls a protocol error of the client's ("ERROR ..."). Over h2 only:
  /old      301 -> /index.html
  /hang     head and a few bytes, then the stream stays open
  /cut      head and a few bytes, then the connection is closed (with a close_notify: only END_STREAM is missing)
  /h1only   RST_STREAM HTTP_1_1_REQUIRED before any head        /garbage  bytes that are not frames
  /forge    a header value with a CR LF in it"""
import mimetypes, os, socket, ssl, sys, threading, time
import h2.config, h2.connection, h2.errors, h2.events

args = sys.argv[1:]
ALT = None
if "--alt-svc" in args:
    i = args.index("--alt-svc")
    ALT = args[i + 1]
    del args[i:i + 2]
PORT, ROOT, CERT, KEY, LOG = int(args[0]), os.path.abspath(args[1]), args[2], args[3], args[4]


def note(line):
    with open(LOG, "a") as f:
        f.write(line + "\n")


def lookup(path):
    fp = os.path.normpath(os.path.join(ROOT, path.split("?")[0].lstrip("/") or "index.html"))
    if fp.startswith(ROOT) and os.path.isfile(fp):
        with open(fp, "rb") as f:
            return 200, mimetypes.guess_type(fp)[0] or "application/octet-stream", f.read()
    return 404, "text/html", b"<p>not found</p>"


def http1(s):
    d = b""
    while b"\r\n\r\n" not in d:
        r = s.recv(65536)
        if not r:
            return
        d += r
    head, body = d.split(b"\r\n\r\n", 1)
    method, path = head.decode().split(" ")[:2]
    want = [int(l.split(":")[1]) for l in head.decode().split("\r\n") if l.lower().startswith("content-length:")]
    while want and len(body) < want[0]:
        body += s.recv(65536)
    note("h1 %s %s %s" % (method, path, body.decode()))
    st, ct, out = (200, "text/html", b"<p>posted</p>") if method == "POST" else lookup(path)
    s.sendall(b"HTTP/1.0 %d x\r\nContent-Type: %s\r\n\r\n" % (st, ct.encode()) + out)
    s.unwrap()


def http2(s):
    c = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False, header_encoding="utf-8",
                                                             normalize_outbound_headers=False, validate_outbound_headers=False))
    req = None
    c.initiate_connection()
    s.sendall(c.data_to_send())

    def read():
        nonlocal req
        d = s.recv(65536)
        if not d:
            return False
        for e in c.receive_data(d):
            if isinstance(e, h2.events.RequestReceived):
                req = (e.stream_id, dict(e.headers))
        s.sendall(c.data_to_send())
        return True

    while req is None:
        if not read():
            return
    sid, h = req
    path = h[":path"]
    note("h2 %s %s" % (h[":method"], path))

    def head(st, ct, extra=()):
        c.send_headers(sid, [(":status", str(st)), ("content-type", ct)] + ([("alt-svc", ALT)] if ALT else []) + list(extra))
        s.sendall(c.data_to_send())

    def body(data, end=True):
        o = 0
        while o < len(data):
            n = min(c.local_flow_control_window(sid), 16384, len(data) - o)
            if n <= 0:
                if not read():
                    return
                continue
            c.send_data(sid, data[o:o + n])
            s.sendall(c.data_to_send())
            o += n
        if end:
            c.end_stream(sid)
            s.sendall(c.data_to_send())

    if path == "/old":
        head(301, "text/html", [("location", "/index.html")]); body(b"moved")
    elif path == "/hang":
        head(200, "text/html"); body(b"<h1>still streaming</h1>", end=False); time.sleep(60)
    elif path == "/cut":
        head(200, "text/html"); body(b"<h1>cut short</h1>", end=False); s.unwrap(); return
    elif path == "/h1only":
        c.reset_stream(sid, h2.errors.ErrorCodes.HTTP_1_1_REQUIRED); s.sendall(c.data_to_send())
    elif path == "/garbage":
        s.sendall(b"HTTP/1.1 400 what is this\r\n\r\n" * 4)
    elif path == "/forge":
        head(200, "text/html", [("x-a", "b\r\nlocation: /stolen.html")]); body(b"forged")
    else:
        st, ct, data = lookup(path)
        head(st, ct); body(data)
    s.settimeout(5)
    while read():
        pass


def one(sock, ctx):
    try:
        s = ctx.wrap_socket(sock, server_side=True)
        (http2 if s.selected_alpn_protocol() == "h2" else http1)(s)
    except (OSError, ssl.SSLError):
        pass
    except Exception as e:
        note("ERROR %s: %s" % (type(e).__name__, e))
    finally:
        try:
            s.close()
        except (OSError, NameError, UnboundLocalError):
            sock.close()


CTX = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
CTX.load_cert_chain(CERT, KEY)
CTX.set_alpn_protocols(["h2", "http/1.1"])
ls = socket.create_server(("127.0.0.1", PORT))
while True:
    c0, _ = ls.accept()
    threading.Thread(target=one, args=(c0, CTX), daemon=True).start()
