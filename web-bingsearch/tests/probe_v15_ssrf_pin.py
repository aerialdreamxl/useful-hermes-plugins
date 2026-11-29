"""Acceptance probe for web-bingsearch v1.5 SSRF fixes (F19-a/b/c).

Run with the same interpreter the gateway uses (store python), NO external network:
  * F19-a : resolution failure / empty answer -> refused (fail-closed),
            never the old gaierror->pass
  * F19-c : a hung getaddrinfo cannot outlive dns_timeout_secs — the guard returns
            a rejection quickly instead of freezing the process
  * F19-b : DNS rebinding TOCTOU mock — resolver answers "public" (verified) once,
            then flips to a decoy address. The fetch must still land on the VERIFIED
            address (pin proxy), proving check-time IP == connect-time IP.
            Also: unregistered hosts are refused by the pin proxy (403 fail-closed);
            redirect chains re-guard + re-pin per hop; a redirect that flips into
            the private range is refused at the hop.
  * misc  : BING_ALLOW_PRIVATE_FETCH=1 keeps bypass semantics (scheme/host syntax
            still enforced, direct v1.4 path); snapshot carries dns_timeout_secs;
            NO_PROXY bypass of the pin proxy is detected and refused.

All fetches go to local mock servers; "public" verdicts come from patched
isPrivateFetchHost (controlled fake, no real DNS). primp is loaded in-proc here
(same as subprocess_isolation=false); parent-process purity stays covered by
probe_v14_isolation_guards.py [7].
"""

import importlib.util
import os
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # plugin dir (this file lives in tests/)
if not os.path.isfile(os.path.join(HERE, "__init__.py")):
    HERE = r"D:\01-AI\Hermes-Agent\Data\plugins\custom-plugins\web-bingsearch"
INIT = os.path.join(HERE, "__init__.py")
FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("   | " + str(detail)) if detail else ""))
    if not ok:
        FAILS.append(name)


def load(tag):
    spec = importlib.util.spec_from_file_location("bing_v15_probe_" + tag, INIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    def __init__(self, settings=None):
        self.s = dict(settings or {})

    def get_config(self, key, default=None):
        return self.s.get(key, default)

    def set_config(self, key, value):
        self.s[key] = value


real_gai = socket.getaddrinfo


def mockAnswer(ip):
    # getaddrinfo-shaped result; the port here is ignored by the guard (URL port wins)
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


print("=== [0] load ===")
mod = load("a")
check("primp not in sys.modules after plugin import", "primp" not in sys.modules)
mod._pluginCtx = FakeCtx({"dns_timeout_secs": 5})
check("dns_timeout_secs read via settings", mod.readIntSetting("dns_timeout_secs", 5) == 5)
mod._pluginCtx = FakeCtx({})
check("dns_timeout_secs missing -> default 5", mod.readIntSetting("dns_timeout_secs", 5) == 5)

print()
print("=== [1] F19-a: unresolvable domain is REFUSED (was: passed as public) ===")


def gai_fail(host, *a, **kw):
    if host == "does-not-exist.test.invalid":
        raise socket.gaierror(-2, "Name or service not known (fake)")
    return real_gai(host, *a, **kw)


socket.getaddrinfo = gai_fail
try:
    r = mod.checkExtractUrlAllowed("http://does-not-exist.test.invalid/x")
    check("resolution error -> blocked", r is not None and "cannot pin" in r, r)
    ips, err = mod._resolveHostBounded("does-not-exist.test.invalid")
    check("_resolveHostBounded returns (None, reason)", ips is None and err is not None, err)
    check("isPrivateFetchHost fail-closed on resolution error", mod.isPrivateFetchHost("does-not-exist.test.invalid") is True)
    r2 = mod.checkExtractUrlAllowed("https://***@does-not-exist.test.invalid/x")
    check("userinfo trick on unresolvable host still blocked", r2 is not None, r2)
finally:
    socket.getaddrinfo = real_gai

print()
print("=== [2] F19-c: hung getaddrinfo -> bounded wait, refused (fail-closed) ===")
release = threading.Event()


def gai_hang(host, *a, **kw):
    if host == "slow-dns.test.invalid":
        release.wait(30)  # resolver hangs ~forever (mock)
        return mockAnswer("127.0.0.1")
    return real_gai(host, *a, **kw)


socket.getaddrinfo = gai_hang
mod2 = load("b")
mod2._pluginCtx = FakeCtx({"dns_timeout_secs": 1})
try:
    t0 = time.monotonic()
    r = mod2.checkExtractUrlAllowed("http://slow-dns.test.invalid/x")
    dt = time.monotonic() - t0
    check("DNS hang -> refused with timeout reason", r is not None and "timed out" in r, r)
    check("bounded wait (~dns_timeout_secs, not 30s)", 0.8 <= dt < 4.0, "%.2fs" % dt)
finally:
    release.set()
    socket.getaddrinfo = real_gai

print()
print("=== [3] F19-a: resolution succeeds but returns NO usable address -> refused ===")


def gai_empty(host, *a, **kw):
    if host == "empty-answer.test.invalid":
        return []
    return real_gai(host, *a, **kw)


socket.getaddrinfo = gai_empty
try:
    r = mod.checkExtractUrlAllowed("http://empty-answer.test.invalid/x")
    check("empty DNS answer -> blocked", r is not None and "no usable address" in r, r)
finally:
    socket.getaddrinfo = real_gai

print()
print("=== [4] F19-b: DNS rebinding — resolver flips AFTER the guard's answer must not move the connection ===")
import http.server
import socketserver


class Origin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"MOCK-ORIGIN Host=" + self.headers.get("Host", "?").encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Decoy(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"DECOY-HIT: rebinding leaked into the connection"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


# two loopback addresses, SAME port: verified=127.0.0.1, attacker-flip=127.0.0.2
probe = socket.socket()
probe.bind(("127.0.0.1", 0))
P = probe.getsockname()[1]
probe.close()
srv = socketserver.TCPServer(("127.0.0.1", P), Origin)
decoy = socketserver.TCPServer(("127.0.0.2", P), Decoy)
threading.Thread(target=srv.serve_forever, daemon=True).start()
threading.Thread(target=decoy.serve_forever, daemon=True).start()

mod3 = load("c")
mod3._pluginCtx = FakeCtx({})
real_priv = mod3.isPrivateFetchHost
flip = {"n": 0}


def gai_flipper(host, *a, **kw):
    if host == "rebind.test.invalid":
        flip["n"] += 1
        # first answer (the guard's) = verified mock; EVERY later answer flips to decoy.
        # Anything that re-resolves after the guard (like unpinned primp did in v1.4)
        # would silently connect to the decoy.
        return mockAnswer("127.0.0.1" if flip["n"] == 1 else "127.0.0.2")
    return real_gai(host, *a, **kw)


def fake_public(host):
    h = str(host).lower()
    if h in ("127.0.0.1", "rebind.test.invalid"):
        return False  # pretend the mock origin IP is a verified public address
    return real_priv(host)


try:
    socket.getaddrinfo = gai_flipper
    mod3.isPrivateFetchHost = fake_public
    got = mod3.crawlUrlRawHtmlStealth("http://rebind.test.invalid:%d/x" % P)
    check("fetch landed on the verified IP, not the flipped decoy",
          got.startswith("MOCK-ORIGIN"), got[:70])
    check("Host header kept the original domain", "rebind.test.invalid" in got, got[:90])
    check("resolver already flipped (re-resolution would leak)",
          mockAnswer("127.0.0.2") == gai_flipper("rebind.test.invalid"), "flip active")
    # sanity: the flipped address really is reachable and would say DECOY
    s = socket.create_connection(("127.0.0.2", P), timeout=5)
    s.sendall(("GET /x HTTP/1.1\r\nHost: rebind.test.invalid:%d\r\n\r\n" % P).encode("latin-1"))
    raw = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        raw += chunk
    s.close()
    check("decoy sanity (flip target would leak if re-resolved)", b"200" in raw[:20] and b"DECOY-HIT" in raw, raw[:60])
    # and the guard itself extracted the verified pins for this exact URL shape
    flip["n"] = 0
    reason, pins = mod3.checkExtractUrlAllowedWithPins("http://rebind.test.invalid:%d/x" % P)
    check("guard pins the VERIFIED address (ip, url-port)", reason is None and pins == [("127.0.0.1", P)], (reason, pins))
finally:
    socket.getaddrinfo = real_gai
    srv.shutdown()
    srv.server_close()
    decoy.shutdown()
    decoy.server_close()

print()
print("=== [5] F19-b: pin proxy refuses hosts that never passed the guard ===")
mod5 = load("e")
mod5._pluginCtx = FakeCtx({})
proxy = mod5._PinnedProxy()
proxy.start()
try:
    pport = int(proxy.baseUrl.rsplit(":", 1)[1])
    s = socket.create_connection(("127.0.0.1", pport), timeout=5)
    s.sendall(b"CONNECT nobody.test.invalid:443 HTTP/1.1\r\nHost: nobody.test.invalid\r\n\r\n")
    resp = s.recv(1024)
    s.close()
    check("unregistered CONNECT refused", b"403" in resp, resp[:60])
    s = socket.create_connection(("127.0.0.1", pport), timeout=5)
    s.sendall(b"GET http://unregistered.test.invalid:80/ HTTP/1.1\r\nHost: unregistered.test.invalid\r\n\r\n")
    resp = s.recv(1024)
    s.close()
    check("unregistered absolute-form refused", b"403" in resp, resp[:60])
    proxy.registerPins("http://ok.test.invalid/x", [("127.0.0.1", 9)])  # port 9 = closed
    s = socket.create_connection(("127.0.0.1", pport), timeout=8)
    s.sendall(b"GET http://ok.test.invalid/x HTTP/1.1\r\nHost: ok.test.invalid\r\n\r\n")
    resp = s.recv(1024)
    s.close()
    check("registered but dead target -> 502 (table gate passed, connect failed)", b"502" in resp, resp[:60])
finally:
    proxy.stop()

print()
print("=== [6] semantics kept: F18 signatures + bypass env ===")
check("checkExtractUrlAllowed still returns str-or-None",
      mod.checkExtractUrlAllowed("file:///etc/passwd") is not None
      and mod.checkExtractUrlAllowed("http://10.0.0.1/") is not None
      and mod.checkExtractUrlAllowed("http://127.0.0.1/") is not None
      and mod.checkExtractUrlAllowed("gopher://example.com/") is not None)
os.environ["BING_ALLOW_PRIVATE_FETCH"] = "1"
try:
    check("BING_ALLOW_PRIVATE_FETCH=1 bypasses private check", mod.checkExtractUrlAllowed("http://127.0.0.1/") is None)
    reason, pins = mod.checkExtractUrlAllowedWithPins("http://127.0.0.1/")
    check("bypass mode -> (None, None) no pins", reason is None and pins is None, (reason, pins))
    check("bypass STILL blocks bad scheme", "blocked scheme" in (mod.checkExtractUrlAllowed("file:///x") or ""))
    check("bypass STILL blocks host syntax", "no host" in (mod.checkExtractUrlAllowed("http://") or ""))
finally:
    del os.environ["BING_ALLOW_PRIVATE_FETCH"]
check("public ip literal allowed", mod.checkExtractUrlAllowed("http://93.184.216.34/") is None)
check("metadata endpoint still blocked",
      "private/loopback" in (mod.checkExtractUrlAllowed("http://169.254.169.254/latest/meta-data/") or ""))
check("userinfo trick still blocked",
      "private/loopback" in (mod.checkExtractUrlAllowed("https://x@10.0.0.1/") or ""))
check("bad numeric literal still blocked", mod.checkExtractUrlAllowed("http://999.999.1/") is not None)
check("bad port literal -> invalid url (no crash)",
      "invalid url" in (mod.checkExtractUrlAllowed("http://example.com:abc/") or ""),
      mod.checkExtractUrlAllowed("http://example.com:abc/"))
check("IPv6 literal loopback still blocked", mod.checkExtractUrlAllowed("http://[::1]/") is not None)

print()
print("=== [7] snapshot carries dns_timeout_secs to the worker ===")
mod6 = load("f")
mod6._pluginCtx = FakeCtx({"dns_timeout_secs": 7})
snap = mod6._snapshotSettings()
check("dns_timeout_secs in settings snapshot", snap.get("dns_timeout_secs") == 7, snap.get("dns_timeout_secs"))

print()
print("=== [8] end-to-end (in-proc, mocked): redirect hop re-guards and re-pins ===")


class Redir(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", "http://final.test.invalid:%d/final" % hop2_port)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


class Final(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = b"FINAL-HIT"
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


r_srv = socketserver.TCPServer(("127.0.0.1", 0), Redir)
r_port = r_srv.server_address[1]
f_srv = socketserver.TCPServer(("127.0.0.2", 0), Final)
hop2_port = f_srv.server_address[1]
threading.Thread(target=r_srv.serve_forever, daemon=True).start()
threading.Thread(target=f_srv.serve_forever, daemon=True).start()
mod7 = load("g")
mod7._pluginCtx = FakeCtx({})
hop2_real = mod7.isPrivateFetchHost


def gai_hops(host, *a, **kw):
    if host == "redirect.test.invalid":
        return mockAnswer("127.0.0.1")
    if host == "final.test.invalid":
        return mockAnswer("127.0.0.2")
    return real_gai(host, *a, **kw)


def fake_public2(host):
    h = str(host).lower()
    if h in ("127.0.0.1", "127.0.0.2", "redirect.test.invalid", "final.test.invalid"):
        return False
    return hop2_real(host)


socket.getaddrinfo = gai_hops
mod7.isPrivateFetchHost = fake_public2
try:
    got = mod7.crawlUrlRawHtmlStealth("http://redirect.test.invalid:%d/start" % r_port)
    check("redirect chain followed, second hop re-guarded+re-pinned", got.strip() == "FINAL-HIT", repr(got[:40]))
finally:
    socket.getaddrinfo = real_gai
    r_srv.shutdown()
    r_srv.server_close()
    f_srv.shutdown()
    f_srv.server_close()

print()
print("=== [9] redirect that flips into the private range is blocked at the hop ===")


class RedirToPrivate(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", "http://evil.internal:80/admin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


p_srv = socketserver.TCPServer(("127.0.0.1", 0), RedirToPrivate)
p_port = p_srv.server_address[1]
threading.Thread(target=p_srv.serve_forever, daemon=True).start()
mod8 = load("h")
mod8._pluginCtx = FakeCtx({})
hop3_real = mod8.isPrivateFetchHost


def gai_private_jump(host, *a, **kw):
    if host == "jump.test.invalid":
        return mockAnswer("127.0.0.1")
    if host == "evil.internal":
        return mockAnswer("10.0.0.1")  # attacker flips the redirect target into the private range
    return real_gai(host, *a, **kw)


def fake_public3(host):
    h = str(host).lower()
    if h in ("127.0.0.1", "jump.test.invalid"):
        return False
    return hop3_real(host)


socket.getaddrinfo = gai_private_jump
mod8.isPrivateFetchHost = fake_public3
try:
    try:
        mod8.crawlUrlRawHtmlStealth("http://jump.test.invalid:%d/go" % p_port)
        check("redirect to private target refused", False, "no error raised")
    except RuntimeError as e:
        check("redirect to private target refused", "blocked url" in str(e) and "private" in str(e), str(e)[:110])
finally:
    socket.getaddrinfo = real_gai
    p_srv.shutdown()
    p_srv.server_close()

print()
print("=== [10] NO_PROXY bypass-of-pin detection (fail-closed) ===")
mod9 = load("i")
mod9._pluginCtx = FakeCtx({})
saved = {k: os.environ.get(k) for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")}


def restore_env():
    for k in list(saved):
        os.environ.pop(k, None)
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v


try:
    os.environ["HTTP_PROXY"] = "http://upstream.invalid:8080"
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    check("NO_PROXY 127.0.0.1 detected as pin-bypass", mod9._noProxyBypassesLocal() is True)
    try:
        mod9.crawlUrlRawHtmlStealth("http://example.com/")
        check("fetch refused when NO_PROXY would bypass pin", False, "no error raised")
    except RuntimeError as e:
        check("fetch refused when NO_PROXY would bypass pin", "bypass the DNS pin proxy" in str(e), str(e)[:90])
    del os.environ["NO_PROXY"]
    check("upstream proxy WITHOUT NO_PROXY -> not flagged", mod9._noProxyBypassesLocal() is False)
    os.environ["no_proxy"] = "*"
    check("lowercase no_proxy=* flagged", mod9._noProxyBypassesLocal() is True)
    restore_env()
    check("no ambient proxy at all -> not flagged", mod9._noProxyBypassesLocal() is False)
finally:
    restore_env()

print()
print("=== [11] exemption path keeps v1.4 direct behavior (no pin proxy) ===")
mod10 = load("j")
mod10._pluginCtx = FakeCtx({})
os.environ["BING_ALLOW_PRIVATE_FETCH"] = "1"
try:
    # 127.0.0.1:9 (closed) with real resolver: direct path, no guard, no pins —
    # the error must be a connection-level one, NOT a "blocked url" guard error.
    try:
        mod10.crawlUrlRawHtmlStealth("http://127.0.0.1:9/x")
        check("exempt direct fetch attempted", False, "connection unexpectedly worked")
    except Exception as e:
        check("exempt mode errors at CONNECT level, not guard", "blocked" not in str(e), "%s: %s" % (type(e).__name__, str(e)[:90]))
finally:
    del os.environ["BING_ALLOW_PRIVATE_FETCH"]

print()
print("SUMMARY: %d checks failed" % len(FAILS))
if FAILS:
    for f in FAILS:
        print("  FAILED: " + f)
sys.exit(1 if FAILS else 0)
