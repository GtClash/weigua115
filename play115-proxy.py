#!/usr/bin/env python3
"""play115: local 115 direct-link resolver for STRM playback.

STRM files point at http://<LAN-IP>:12366/play115/<pickcode>/.../<file>;
this service resolves the pickcode to a 115 direct URL (cached 600s),
then streams/proxies with Range support. Only 410 (expired direct
link) is re-resolved, with a small retry cap; 401/403/429 stop
immediately (no fallback, no retry) and start a cooldown, to avoid
hammering 115 into stricter risk control. Optional auth via the
PLAY115_TOKEN environment variable (see below).

The 115 RSA cipher is NOT vendored here: it is the runtime
dependency p115rsacipher (by ChenyangGao), installed by the user
into /opt/play115-vendor (see README step 6 and NOTICE.md). This
repository contains no p115rsacipher source code.
"""
import http.server, urllib.request, urllib.error, urllib.parse, shutil, time, threading, json, os, re, hmac, sys, socket, ipaddress
from collections import OrderedDict

# --- 115 RSA cipher: runtime dependency, not vendored ---
# Installed by the user into the vendor directory (README step 6),
# the same pip --target pattern inc115 uses for py115. Nothing of
# p115rsacipher is copied into this repository.
VENDOR_DIR = os.environ.get("PLAY115_VENDOR", "/opt/play115-vendor")
if os.path.isdir(VENDOR_DIR) and VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)
try:
    from p115rsacipher import encrypt as rsa_encrypt, decrypt as rsa_decrypt
except ImportError as e:
    raise SystemExit(
        "p115rsacipher is not installed: pip3 install --target "
        "/tmp/p115rsacipher-vendor p115rsacipher==0.0.1, then copy it "
        "to /opt/play115-vendor (see README step 6)") from e

# Local 115 resolver: STRM path /play115/<pickcode>/<...>/<file>
# Resolve via proapi.115.com/app/chrome/downurl (RSA payload, webapi fallback)
# with cookie (0600 file). RSA cipher: p115rsacipher runtime
# dependency (ChenyangGao; not vendored, see header/NOTICE).
# Cache (TTL 600, LRU-capped), Range streaming, proxy-side redirect
# following, 410-only re-resolve retry, 401/403/429 cooldown.
#
# Auth (optional, PLAY115_TOKEN): STRM files are plain URLs opened by
# the player, so they cannot carry a custom header; the token must
# therefore travel in the query string: .../file.mkv?token=<TOKEN>
# (the STRM generator has to append it; existing STRMs without it
# will get 401 once a token is set). Header forms are also accepted
# for non-STRM clients: "X-Play115-Token: <TOKEN>" or
# "Authorization: Bearer <TOKEN>". Comparison is constant-time
# (hmac.compare_digest). Query tokens can leak via logs/history --
# log_message is disabled below, and this service should still only
# be bound to loopback/LAN, never exposed to the public internet.
# With no token set the service is unauthenticated: anyone who can
# reach the port can play anything in the account by pickcode.
COOKIE_FILE = "/opt/play115-cookie.json"
TOKEN = os.environ.get("PLAY115_TOKEN", "")

def _env_int(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, "")))
    except ValueError:
        return default

TTL = _env_int("PLAY115_TTL", 600)
CACHE_MAX = _env_int("PLAY115_CACHE_MAX", 512)
MAX_CONCURRENT = _env_int("PLAY115_MAX_CONCURRENT", 16)
MAX_REDIRECTS = _env_int("PLAY115_MAX_REDIRECTS", 5, minimum=0)
COOLDOWN = _env_int("PLAY115_COOLDOWN", 300)  # seconds, after 401/403/429
BLOCK_STATUSES = (401, 403, 429)  # risk-control/auth: never retry/fallback

cache = OrderedDict()  # (pickcode, ua) -> (location, expiry), LRU order
lock = threading.Lock()
_cookie = {"value": None, "mtime": 0}
_cooldown = {"until": 0.0, "status": None}
_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT)
_resolve_locks = {}  # key -> [threading.Lock, refcount]

class ResolveBlocked(Exception):
    """115 answered 401/403/429 (or a cooldown from one is active)."""
    def __init__(self, status, retry_after):
        super().__init__(f"115 returned {status}; cooling down {retry_after}s")
        self.status = status
        self.retry_after = retry_after

def _record_cooldown(status, headers=None):
    dur = COOLDOWN
    if headers is not None:
        try:
            dur = max(60, min(3600, int(headers.get("Retry-After", ""))))
        except (TypeError, ValueError):
            pass
    with lock:
        _cooldown["until"] = max(_cooldown["until"], time.time() + dur)
        _cooldown["status"] = status
        return max(1, int(_cooldown["until"] - time.time()))

def _cooldown_remaining():
    with lock:
        left = _cooldown["until"] - time.time()
        return (max(1, int(left)), _cooldown["status"]) if left > 0 else (0, None)

def _cleanup_locked(now):
    for k in [k for k, v in cache.items() if v[1] <= now]:
        del cache[k]

def _cache_get(key):
    now = time.time()
    with lock:
        _cleanup_locked(now)
        hit = cache.get(key)
        if hit:
            cache.move_to_end(key)
            return hit[0]
    return None

def _cache_put(key, loc):
    now = time.time()
    with lock:
        _cleanup_locked(now)
        cache[key] = (loc, now + TTL)
        cache.move_to_end(key)
        while len(cache) > CACHE_MAX:
            cache.popitem(last=False)  # evict least-recently-used

def cookie_header():
    try:
        mt = os.path.getmtime(COOKIE_FILE)
    except OSError:
        return None
    with lock:
        if _cookie["value"] and _cookie["mtime"] == mt:
            return _cookie["value"]
    with open(COOKIE_FILE) as f:
        d = json.load(f)
    c = d.get("cookie") or {}
    val = "; ".join(f"{k}={c[k]}" for k in ("UID", "CID", "SEID", "KID") if c.get(k))
    with lock:
        _cookie["value"] = val
        _cookie["mtime"] = mt
    return val

class NoRedir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
# 115 must stay DIRECT: explicit empty ProxyHandler ignores *_proxy env.
_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedir)

def pickcode_of(path):
    m = re.match(r"^/play115/([A-Za-z0-9]+)/", urllib.parse.urlparse(path).path)
    return m.group(1) if m else None

def resolve_direct(pickcode, ua):
    ck = cookie_header()
    if not ck:
        return None
    ua = ua or "Mozilla/5.0"
    # primary: proapi chrome/downurl (no size limit), RSA-encrypted payload
    try:
        payload = rsa_encrypt(json.dumps({"pickcode": pickcode}))
        body = urllib.parse.urlencode({"data": payload.decode()}).encode()
        url = "https://proapi.115.com/app/chrome/downurl?t=" + str(int(time.time()))
        req = urllib.request.Request(url, data=body, headers={
            "Cookie": ck, "User-Agent": ua,
            "Content-Type": "application/x-www-form-urlencoded",
        })
        with _direct.open(req, timeout=20) as r:
            b = json.loads(r.read())
        if b.get("state") and b.get("data"):
            dec = json.loads(rsa_decrypt(b["data"]))
            for v in dec.values():
                if isinstance(v, dict):
                    u = v.get("url")
                    if isinstance(u, dict) and u.get("url"):
                        return u["url"]
                    if isinstance(u, str) and u:
                        return u
    except urllib.error.HTTPError as e:
        if e.code in BLOCK_STATUSES:
            # Auth/risk-control answer: do NOT fall through to the
            # fallback endpoint, that only adds pressure on the account.
            raise ResolveBlocked(e.code, _record_cooldown(e.code, e.headers))
        # other HTTP errors: fall through to webapi fallback below
    except ResolveBlocked:
        raise
    except Exception:
        pass
    # fallback: webapi (small files only)
    url = "https://webapi.115.com/files/download?" + urllib.parse.urlencode({"pickcode": pickcode})
    req = urllib.request.Request(url, headers={
        "Cookie": ck, "User-Agent": ua, "Referer": "https://115.com/",
    })
    try:
        with _direct.open(req, timeout=20) as r:
            b = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code in BLOCK_STATUSES:
            raise ResolveBlocked(e.code, _record_cooldown(e.code, e.headers))
        raise
    for cand in (b.get("file_url"), (b.get("data") or {}).get("file_url")
                 if isinstance(b.get("data"), dict) else None,
                 (b.get("data") or {}).get("url") if isinstance(b.get("data"), dict) else None,
                 b.get("url")):
        if cand:
            return cand
    return None

def _validate_public_url(url):
    """SSRF guard for 115-returned direct/redirect URLs: http(s)
    only, no URL credentials, and every resolved address must be a
    global (public) IP. Private/loopback/link-local/reserved/
    multicast/unspecified targets are refused, so a poisoned or
    redirected direct link cannot make this service fetch LAN or
    loopback services. (DNS is re-resolved by urllib afterwards,
    so this is a check, not a pin; it still blocks literal and
    normally-resolving private targets.)"""
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise RuntimeError("direct URL is not http(s) with a host")
    if p.username or p.password:
        raise RuntimeError("direct URL with embedded credentials refused")
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        raise RuntimeError("direct URL has an invalid port")
    try:
        infos = socket.getaddrinfo(p.hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise RuntimeError(f"direct URL host does not resolve: {e}")
    if not infos:
        raise RuntimeError("direct URL host does not resolve")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise RuntimeError(
                f"direct URL resolves to non-public address {ip}, refused")

class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_GET(self): self.proxy()
    def do_HEAD(self): self.proxy()
    def authorized(self):
        if not TOKEN:
            return True
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        given = (qs.get("token") or [""])[0]
        if not given:
            given = self.headers.get("X-Play115-Token", "")
        if not given:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                given = auth[7:].strip()
        return hmac.compare_digest(given.encode(), TOKEN.encode())
    def send_text(self, status, text, extra=()):
        body = text.encode()
        self.send_response(status)
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)
    def fetch(self, url, method, headers):
        # Follow redirects here instead of handing Location to the
        # client: the direct URL is a signed, account-bound link and
        # must not leak to whoever can reach this proxy.
        for _ in range(MAX_REDIRECTS + 1):
            _validate_public_url(url)  # initial URL and every redirect
            req = urllib.request.Request(url, method=method, headers=headers)
            try:
                r = opener.open(req, timeout=30)
                status, hdrs, fp = r.status, r.headers, r
            except urllib.error.HTTPError as e:
                status, hdrs, fp = e.code, e.headers, e
            loc = hdrs.get("Location") if hdrs else None
            if status not in (301, 302, 303, 307, 308) or not loc:
                return status, hdrs, fp
            try: fp.close()
            except Exception: pass
            url = urllib.parse.urljoin(url, loc)
            if urllib.parse.urlparse(url).scheme not in ("http", "https"):
                raise RuntimeError("redirect to non-http(s) URL refused")
        raise RuntimeError(f"too many redirects (>{MAX_REDIRECTS})")
    def resolve(self, ua):
        pc = pickcode_of(self.path)
        if not pc:
            return None
        # Key by pickcode (not full path): same file via different
        # STRM names/token query shares one entry, and concurrent
        # requests for it dedupe onto a single 115 resolve.
        key = (pc, ua)
        hit = _cache_get(key)  # cached links keep playing in cooldown
        if hit:
            return hit
        left, status = _cooldown_remaining()
        if left:
            raise ResolveBlocked(status, left)
        with lock:
            entry = _resolve_locks.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                hit = _cache_get(key)  # double-check after waiting
                if hit:
                    return hit
                left, status = _cooldown_remaining()
                if left:
                    raise ResolveBlocked(status, left)
                loc = resolve_direct(pc, ua)
                if loc:
                    _cache_put(key, loc)
                return loc
        finally:
            with lock:
                entry[1] -= 1
                if entry[1] == 0:
                    _resolve_locks.pop(key, None)
    def proxy(self):
        if not self.authorized():
            self.send_text(401, "unauthorized")
            return
        if not _semaphore.acquire(timeout=10):
            self.send_text(503, "too many concurrent streams",
                           (("Retry-After", "5"),))
            return
        try:
            self._proxy()
        finally:
            _semaphore.release()
    def _proxy(self):
        ua = self.headers.get("User-Agent", "")
        headers = {"User-Agent": ua}
        if self.headers.get("Range"): headers["Range"] = self.headers["Range"]
        pc = pickcode_of(self.path)
        try:
            loc = self.resolve(ua)
            if not loc:
                raise RuntimeError("resolve failed (no cookie or no direct url)")
            status, hdrs, fp = self.fetch(loc, self.command, headers)
            # Only 410 (expired signed link) earns a re-resolve, capped
            # at 2 retries. 401/403/429 mean auth/risk control: stop,
            # record cooldown, never retry into a stricter block.
            for attempt in range(2):
                if status != 410:
                    break
                with lock: cache.pop((pc, ua), None)
                try: fp.close()
                except Exception: pass
                time.sleep(1 + attempt)
                loc = self.resolve(ua)
                if not loc:
                    raise RuntimeError("re-resolve after 410 failed")
                status, hdrs, fp = self.fetch(loc, self.command, headers)
            if status in BLOCK_STATUSES:
                if status != 429:  # link itself is dead; 429 may recover
                    with lock: cache.pop((pc, ua), None)
                retry_after = _record_cooldown(status, hdrs)
                try: fp.close()
                except Exception: pass
                self.send_text(503, f"115 returned {status}; cooling down",
                               (("Retry-After", str(retry_after)),))
                return
        except ResolveBlocked as e:
            self.send_text(503, str(e), (("Retry-After", str(e.retry_after)),))
            return
        except Exception as e:
            self.send_text(502, str(e))
            return
        self.send_response(status)
        has_length = False
        for k, v in hdrs.items():
            if k.lower() in ("transfer-encoding", "connection",
                             "location", "set-cookie"):
                continue
            if k.lower() == "content-length":
                has_length = True
            self.send_header(k, v)
        if not has_length and self.command == "GET":
            # No length to frame by: close so the client sees EOF.
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        try:
            if self.command == "GET":
                shutil.copyfileobj(fp, self.wfile, 262144)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try: fp.close()
            except Exception: pass
    def log_message(self, *a): pass  # also keeps ?token= out of logs

if __name__ == "__main__":
    # Default loopback only: set PLAY115_BIND to your LAN IP explicitly
    # in the systemd unit to serve other devices, and set
    # PLAY115_TOKEN whenever the bind address is reachable by anyone
    # you would not hand your 115 account to.
    bind = os.environ.get("PLAY115_BIND", "127.0.0.1")
    if TOKEN:
        print("play115: token auth enabled (query ?token= or header)",
              file=sys.stderr, flush=True)
    else:
        print("play115: WARNING PLAY115_TOKEN not set, no authentication; "
              f"anyone who can reach {bind}:12366 can stream from this "
              "115 account by pickcode", file=sys.stderr, flush=True)
    http.server.ThreadingHTTPServer((bind, 12366), H).serve_forever()
