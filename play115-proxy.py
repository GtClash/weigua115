#!/usr/bin/env python3
"""play115: local 115 direct-link resolver for STRM playback.

STRM files point at http://<LAN-IP>:12366/play115/<pickcode>/.../<file>;
this service resolves the pickcode to a 115 direct URL (cached 600s),
then streams/proxies with Range support and re-resolves on 401/403/410.

LICENSE NOTE: the RSA cipher section below is vendored from
p115rsacipher by ChenyangGao (MIT License,
https://pypi.org/project/p115rsacipher/); this file is MIT,
like the rest of this repository. See NOTICE.md.
"""
import http.server, urllib.request, urllib.error, urllib.parse, shutil, time, threading, json, os, re

# --- 115 RSA cipher (p115rsacipher) ---
# encoding: utf-8


from collections.abc import Buffer, Iterator, Sized
from base64 import b64decode, b64encode
from typing import Final

G_kts: Final = b"\xf0\xe5i\xae\xbf\xdc\xbf\x8a\x1aE\xe8\xbe}\xa6s\xb8\xde\x8f\xe7\xc4E\xda\x86\xc4\x9bd\x8b\x14j\xb4\xf1\xaa8\x015\x9e&i,\x86\x00kO\xa564b\xa6*\x96h\x18\xf2J\xfd\xbdk\x97\x8fM\x8f\x89\x13\xb7l\x8e\x93\xed\x0e\rH>\xd7/\x88\xd8\xfe\xfe~\x86P\x95O\xd1\xeb\x83&4\xdbf{\x9c~\x9dz\x812\xea\xb63\xde:\xa9Y4f;\xaa\xba\x81`H\xb9\xd5\x81\x9c\xf8l\x84w\xffTx&_\xbe\xe8\x1e6\x9f4\x80\\E,\x9bv\xd5\x1b\x8f\xcc\xc3\xb8\xf5"
RSA_e: Final = 0x8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b8602136477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad6338c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f10a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683 
RSA_n: Final = 0x10001

to_bytes = int.to_bytes
from_bytes = int.from_bytes


def acc_step(start: int, stop: int, step: int = 1) -> Iterator[tuple[int, int, int]]:
    for i in range(start + step, stop, step):
        yield start, i, step
        start = i
    if start != stop:
        yield start, stop, stop - start


def bytes_xor(v1: Buffer, v2: Buffer, /) -> bytes:
    return to_bytes(
        from_bytes(v1) ^ from_bytes(v2), 
        len(v1 if isinstance(v1, Sized) else memoryview(v1)), 
    )


def gen_key(rand_key: Buffer, sk_len: int, /) -> bytearray:
    xor_key = bytearray(sk_len)
    length = sk_len * (sk_len - 1)
    index = 0
    if not isinstance(rand_key, (bytes, bytearray, memoryview)):
        rand_key = memoryview(rand_key)
    for i in range(sk_len):
        x = (rand_key[i] + G_kts[index]) & 0xff
        xor_key[i] = G_kts[length] ^ x
        length -= sk_len
        index += sk_len
    return xor_key


def pad_pkcs1_v1_5(message: Buffer, /) -> int:
    length = len(message if isinstance(message, Sized) else memoryview(message))
    return from_bytes(b"\x00" + b"\x02" * (126 - length) + b"\x00" + message)


def xor(src: Buffer, key: Buffer, /) -> bytearray:
    src = memoryview(src)
    key = memoryview(key)
    secret = bytearray()
    i = len(src) & 0b11
    if i:
        secret += bytes_xor(src[:i], key[:i])
    for i, j, s in acc_step(i, len(src), len(key)):
        secret += bytes_xor(src[i:j], key[:s])
    return secret


def rsa_encrypt(data: str | Buffer, /) -> bytes:
    if isinstance(data, str):
        data = bytes(data, "utf-8")
    xor_text = bytearray(16)
    tmp = memoryview(xor(data, b"\x8d\xa5\xa5\x8d"))[::-1]
    xor_text += xor(tmp, b"x\x06\xadL3\x86]\x18L\x01?F")
    cipher_data = bytearray()
    view = memoryview(xor_text)
    for l, r, _ in acc_step(0, len(view), 117):
        cipher_data += to_bytes(pow(pad_pkcs1_v1_5(view[l:r]), RSA_n, RSA_e), 128)
    return b64encode(cipher_data)


def rsa_decrypt(cipher_data: str | Buffer, /) -> bytearray:
    cipher_data = memoryview(b64decode(cipher_data))
    data = bytearray()
    for l, r, _ in acc_step(0, len(cipher_data), 128):
        p = pow(from_bytes(cipher_data[l:r]), RSA_n, RSA_e)
        b = to_bytes(p, (p.bit_length() + 0b111) >> 3)
        data += memoryview(b)[b.index(0)+1:]
    m = memoryview(data)
    key_l = gen_key(m[:16], 12)
    tmp = memoryview(xor(m[16:], key_l))[::-1]
    return xor(tmp, b"\x8d\xa5\xa5\x8d")

# --- end cipher ---

# Local 115 resolver: STRM path /play115/<pickcode>/<...>/<file>
# Resolve via proapi.115.com/app/chrome/downurl (RSA payload, webapi fallback)
# with cookie (0600 file). RSA cipher: p115rsacipher (ChenyangGao, MIT).
# Keeps previous cache (TTL 600), Range streaming, 401/403/410 re-resolve retry.
COOKIE_FILE = "/opt/play115-cookie.json"
TTL = 600
cache = {}  # (path, ua) -> (location, expiry)
lock = threading.Lock()
_cookie = {"value": None, "mtime": 0}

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
opener = urllib.request.build_opener(NoRedir)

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
        with urllib.request.urlopen(req, timeout=20) as r:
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
    except Exception:
        pass
    # fallback: webapi (small files only)
    url = "https://webapi.115.com/files/download?" + urllib.parse.urlencode({"pickcode": pickcode})
    req = urllib.request.Request(url, headers={
        "Cookie": ck, "User-Agent": ua, "Referer": "https://115.com/",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        b = json.loads(r.read())
    for cand in (b.get("file_url"), (b.get("data") or {}).get("file_url")
                 if isinstance(b.get("data"), dict) else None,
                 (b.get("data") or {}).get("url") if isinstance(b.get("data"), dict) else None,
                 b.get("url")):
        if cand:
            return cand
    return None

class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_GET(self): self.proxy()
    def do_HEAD(self): self.proxy()
    def fetch(self, url, method, headers):
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            r = opener.open(req, timeout=30)
            return r.status, r.headers, r
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e
    def resolve(self, ua):
        key = (self.path, ua)
        now = time.time()
        with lock:
            hit = cache.get(key)
            if hit and hit[1] > now:
                return hit[0]
        pc = pickcode_of(self.path)
        if not pc:
            return None
        loc = resolve_direct(pc, ua)
        if loc:
            with lock: cache[key] = (loc, now + TTL)
        return loc
    def proxy(self):
        ua = self.headers.get("User-Agent", "")
        headers = {"User-Agent": ua}
        if self.headers.get("Range"): headers["Range"] = self.headers["Range"]
        try:
            loc = self.resolve(ua)
            if not loc:
                raise RuntimeError("resolve failed (no cookie or no direct url)")
            status, hdrs, fp = self.fetch(loc, self.command, headers)
            for attempt in range(3):
                if status not in (401, 403, 410): break
                with lock: cache.pop((self.path, ua), None)
                try: fp.close()
                except Exception: pass
                time.sleep(1 + attempt)
                loc = self.resolve(ua)
                if not loc: break
                status, hdrs, fp = self.fetch(loc, self.command, headers)
        except Exception as e:
            body = str(e).encode()
            self.send_response(502); self.send_header("Content-Length", str(len(body))); self.end_headers()
            if self.command == "GET": self.wfile.write(body)
            return
        self.send_response(status)
        for k, v in hdrs.items():
            if k.lower() not in ("transfer-encoding", "connection"):
                self.send_header(k, v)
        self.end_headers()
        if self.command == "GET":
            try: shutil.copyfileobj(fp, self.wfile, 262144)
            except (BrokenPipeError, ConnectionResetError): pass
    def log_message(self, *a): pass

if __name__ == "__main__":
    http.server.ThreadingHTTPServer((os.environ.get("PLAY115_BIND","0.0.0.0"), 12366), H).serve_forever()
