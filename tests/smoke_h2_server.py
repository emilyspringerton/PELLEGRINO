#!/usr/bin/env python3
"""HTTP/2 fixture for tests/smoke.sh: TLS with ALPN, h2 through hyper-h2 (an independent implementation) and
HTTP/1.0 on the same port for a client that does not ask for h2 -- as a real server does it.

  smoke_h2_server.py PORT ROOT CERT KEY PROTOLOG [--alt-svc VALUE]

Serves files under ROOT. Every request is one line in PROTOLOG ("h2 GET /index.html", "h1 POST /submit"), and so are
every HTTP/2 connection ("h2 connection") and anything hyper-h2 calls a protocol error of the client's ("ERROR ...").
Responses that are under way at the same time are sent in turns, 1000 bytes each. Over h2 only:
  /old      301 -> /index.html
  /hang     head and a few bytes, then the stream stays open
  /cut      head and a few bytes, then the connection is closed (with a close_notify: only END_STREAM is missing)
  /h1only   RST_STREAM HTTP_1_1_REQUIRED before any head        /garbage  bytes that are not frames
  /forge    a header value with a CR LF in it
  /together.html   the page's first half, then NOTHING on this connection until six sub-resources have been asked for on
                   it; then the rest of the page and all six in turns. A client that waits for the page before it asks,
                   or asks for one thing after the other, never gets further.
  /refused.png     RST_STREAM REFUSED_STREAM      /moved.png   302 -> /red.png      /never.png   no answer at all
  /die.png         the whole connection is closed
  /bye.html        the file, then GOAWAY and the end of the connection, as servers do with idle ones
  /flaky.html      the file on a fresh connection; as a later request, the connection is closed without a word"""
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
    note("h2 connection")
    c.initiate_connection()
    s.sendall(c.data_to_send())
    todo, sending, held = [], {}, None  # requests not looked at; stream -> [bytes left, END_STREAM at the end]; a page's 2nd half
    asked, path = 0, ""

    def read():
        d = s.recv(65536)
        if not d:
            return False
        for e in c.receive_data(d):
            if isinstance(e, h2.events.RequestReceived):
                todo.append((e.stream_id, dict(e.headers)))
            elif isinstance(e, h2.events.StreamReset):
                sending.pop(e.stream_id, None)
        s.sendall(c.data_to_send())
        return True

    def head(sid, st, ct, extra=()):
        c.send_headers(sid, [(":status", str(st)), ("content-type", ct)] + ([("alt-svc", ALT)] if ALT else []) + list(extra))

    def turn():
        """one piece of every response that may send; False when none could"""
        moved = False
        for sid in list(sending):
            data, end = sending[sid]
            n = min(c.local_flow_control_window(sid), 1000 if len(sending) > 1 else 16384, len(data))
            if n > 0 or not data:
                c.send_data(sid, data[:n], end_stream=(end and n == len(data)))
                sending[sid][0] = data[n:]
                moved = True
                if n == len(data):
                    del sending[sid]
        s.sendall(c.data_to_send())
        return moved

    while True:
        while todo:
            sid, h = todo.pop(0)
            path = h[":path"]
            asked += 1
            note("h2 %s %s" % (h[":method"], path))
            if path == "/old":
                head(sid, 301, "text/html", [("location", "/index.html")]); sending[sid] = [b"moved", True]
            elif path == "/hang":
                head(sid, 200, "text/html"); sending[sid] = [b"<h1>still streaming</h1>", False]
            elif path == "/cut":
                head(sid, 200, "text/html"); sending[sid] = [b"<h1>cut short</h1>", False]
                turn()
                s.unwrap()
                return
            elif path == "/h1only":
                c.reset_stream(sid, h2.errors.ErrorCodes.HTTP_1_1_REQUIRED)
            elif path == "/refused.png":
                c.reset_stream(sid, h2.errors.ErrorCodes.REFUSED_STREAM)
            elif path == "/moved.png":
                head(sid, 302, "text/html", [("location", "/red.png")]); sending[sid] = [b"", True]
            elif path == "/never.png":
                pass
            elif path == "/die.png" or (path == "/flaky.html" and asked > 1):
                return
            elif path == "/garbage":
                s.sendall(b"HTTP/1.1 400 what is this\r\n\r\n" * 4)
            elif path == "/forge":
                head(sid, 200, "text/html", [("x-a", "b\r\nlocation: /stolen.html")]); sending[sid] = [b"forged", True]
            else:
                st, ct, data = lookup(path)
                head(sid, st, ct)
                sending[sid] = [data, True]
                if path == "/together.html":
                    cut = data.index(b"<!-- half -->")
                    sending[sid] = [data[:cut], False]
                    turn()
                    held = (sid, data[cut:])
        if held and asked < 7:
            if not read():
                raise RuntimeError("the client asked for %d of 6 sub-resources while the page was open" % (asked - 1))
            continue
        if held:
            sending[held[0]] = [held[1], True]
            held = None
        if not sending or not turn():
            if path == "/bye.html" and not sending:
                c.close_connection()
                s.sendall(c.data_to_send())
                s.unwrap()
                return
            s.sendall(c.data_to_send())
            if not read():
                return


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
