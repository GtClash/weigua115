#!/usr/bin/env python3
"""Incremental 115 -> Jellyfin scraper. Detection-first, never full-scans.

- Runs every 2 minutes for the 「未刮」 inbox (under the library
  parent folder, cid 见 INBOX_CID): ONE category/get request
  per run (~720 small requests/day) checks the inbox file count;
  empty/unchanged exits silently after that single request, count>0
  scrapes new title folders immediately, classifies by TMDB
  type/genre/language/origin (see classify_inbox), moves the folder
  into one of the 9 categories and queues metadata back-upload to the
  (moved) title folder. A BARE video file (no title folder) gets a
  「片名 (年份)」 subfolder created in the target category first and is
  moved into it (metadata back-uploads there, never the category root;
  local dest is the title name, not the filename; bare episodes of one
  show merge into the same subfolder). Parked bare files keep their
  metadata local-only - nothing is back-uploaded to the inbox root.
  Ambiguous classification / TMDB no match parks
  the folder in the inbox with a log line for the user to decide -
  never a guessed move. Every parked item carries retry_after and is
  re-listed/re-checked hourly even if the inbox stat never moves, so
  renaming a parked folder reprocesses it. 401/403/429 backs inbox
  detection off 1h. A flock process lock makes overlapping timer
  runs skip. Folders manually classified into a category (local dir
  exists, no state) are compensated on the sweep: state recorded and
  local metadata queued for back-upload, not skipped.
- The parent-folder count check below now runs every 10 min (gated by
  state last_parent_check) plus the 6h full sweep, as the safety net
  for items saved straight into a category. Category/root folder
  update-times do NOT change when
  a title folder inside changes, and the files
  listing returns no folder size/file-count (fc=0). But the folder
  property API category/get DOES return real count/folder_count for the
  parent folder. So each run makes ONE category/get request for
  影视库 and compares count+folder_count against the snapshot;
  only a change triggers a full listing of all 9 categories. ~144
  requests/day, new items found within ~10 min. Blind spots: delete-one
  add-one (net zero) and pure renames do not move the counts; the full
  9-category sweep every 6h is the safety net for those. The old
  probe-rotation snapshots are still maintained in state as fallback
  data but no longer drive detection.
- New folder, or known folder whose update-time changed -> inspect that
  folder only, compare pickcodes against STRMs already in Jellyfin media.
- Scraping (TMDB NFO/poster/STRM) runs only if a TMDB key file exists;
  otherwise new items are reported in the log and left untouched.
- Serial requests, 1s apart; any 403/429/limit response aborts the run.
- After a scrape, the generated metadata (NFO/poster/fanart/clearlogo/
  season posters/episode NFOs/episode thumbs) is queued in state and
  back-uploaded to the same 115 title folder: listing-reconcile first
  (already-landed copy = done, never re-upload), then upload new ->
  listing verify size/sha1 -> delete old same-name metadata copy.
  Uploads serial, >=2s apart; 401/403/429 stops back-upload only (1h
  backoff, pending kept for next run), scraping/probing unaffected.
  Episode thumbs come from TMDB season stills (w780); no still = skip,
  never a fanart crop.
"""
import json, os, re, sys, time, hashlib, hmac, base64, email.utils, secrets, sqlite3
import urllib.request, urllib.parse, urllib.error, xml.sax.saxutils as xu
try:
    import fcntl  # flock process lock (Linux; systemd deployment)
except ImportError:  # pragma: no cover - non-POSIX fallback, lock skipped
    fcntl = None

BASE = "/opt/inc115"
STATE = os.path.join(BASE, "state.json")
COOKIE_FILE = os.path.join(BASE, "cookie.json")
TMDB_KEY_FILE = os.path.join(BASE, "tmdb_key.txt")
# TMDB (api.themoviedb.org / image.tmdb.org) may not be reachable
# direct; when proxy.txt exists it is used for TMDB only. The proxy
# URL (with auth) lives in this 0600 file, never in code. 115
# requests stay DIRECT always.
TMDB_PROXY_FILE = os.path.join(BASE, "proxy.txt")
LOG = os.path.join(BASE, "inc115.log")
# Pause switch for metadata back-upload (e.g. during a 115 upload
# outage). While this file exists, process_backupload is a no-op:
# scraping/probing/enqueue continue, pending queue is kept intact.
# Resume = delete the file.
BACKUPLOAD_PAUSED_FILE = os.path.join(BASE, "backupload_paused")
LOCK_FILE = os.path.join(BASE, "inc115.lock")
# Optional play115 auth token for STRM URLs: env PLAY115_TOKEN wins,
# else this 0600 file. Unset/empty = no token appended (play115 with
# auth disabled). Never hardcode a token in code or STRM templates.
PLAY115_TOKEN_FILE = os.path.join(BASE, "play115_token.txt")
# Parked inbox items are re-listed/re-checked at least this often even
# when the inbox stat never moves, so a rename (which may change
# neither count nor tu) is eventually seen and reprocessed.
PARKED_RETRY_SEC = 3600
JELLYFIN_DB = "/opt/jellyfin/config/data/jellyfin.db"
MEDIA = {"movies": "/opt/jellyfin/media/movies", "tvshows": "/opt/jellyfin/media/tvshows"}
MOVIE_CATS = {"电影", "国语电影"}
CATS = {  # category name -> cid under 影视库 
    "国语电视剧": "REPLACE_WITH_YOUR_CID", "国语电影": "REPLACE_WITH_YOUR_CID",
    "电视剧": "REPLACE_WITH_YOUR_CID", "电影": "REPLACE_WITH_YOUR_CID",
    "动漫": "REPLACE_WITH_YOUR_CID", "纪录片": "REPLACE_WITH_YOUR_CID",
    "TVB 剧集": "REPLACE_WITH_YOUR_CID", "综艺": "REPLACE_WITH_YOUR_CID",
    "台剧": "REPLACE_WITH_YOUR_CID",
}
VIDEO_EXT = {".mkv", ".mp4", ".iso", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".rmvb", ".flv", ".webm"}
INBOX_NAME = "未刮"
INBOX_CID = "REPLACE_WITH_YOUR_CID"  # under 影视库
PARENT_CHECK_SEC = 600  # parent count check cadence (inbox check every 2 min)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

def log(*a):
    line = time.strftime("%F %T") + " " + " ".join(str(x) for x in a)
    print(line, flush=True)
    with open(LOG, "a") as f: f.write(line + "\n")

class LimitError(RuntimeError): pass

def cookie_header():
    c = json.load(open(COOKIE_FILE))["cookie"]
    return "; ".join(f"{k}={v}" for k, v in c.items()) if isinstance(c, dict) else c

CK = None
# Explicit no-proxy opener for 115: domestic exit, must never use a proxy
# (also ignores any *_proxy environment variables).
_direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def api115(cid, limit=500, offset=0):
    global CK
    if CK is None: CK = cookie_header()
    p = {"aid": 1, "cid": cid, "o": "user_ptime", "asc": 0, "offset": offset,
         "show_dir": 1, "limit": limit, "format": "json"}
    u = "https://webapi.115.com/files?" + urllib.parse.urlencode(p)
    r = urllib.request.Request(u, headers={"Cookie": CK, "User-Agent": UA, "Referer": "https://115.com/"})
    try:
        with _direct_opener.open(r, timeout=30) as x: b = json.loads(x.read())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429): raise LimitError(f"115 HTTP {e.code} cid={cid}")
        raise
    if not b.get("state"):
        raise LimitError(f"115 state=false cid={cid} err={b.get('error') or b.get('msg')}")
    time.sleep(1.0)  # serial, low frequency
    return b

def listdir(cid):
    """All rows of one 115 directory, paginated and count-checked:
    the count field must be present, stable across pages and exactly
    matched by fetched rows (no empty/oversized page, no duplicate
    row). A silently truncated listing would make new/changed
    detection miss items, so any mismatch raises instead."""
    out, seen, total, off = [], set(), None, 0
    while total is None or len(out) < total:
        b = api115(cid, 500, off)
        try:
            cnt = int(b.get("count"))
        except (TypeError, ValueError):
            raise RuntimeError(f"listdir cid={cid}: missing/invalid count {b.get('count')!r}")
        if cnt < 0:
            raise RuntimeError(f"listdir cid={cid}: negative count {cnt}")
        if total is None:
            total = cnt
        elif cnt != total:
            raise RuntimeError(f"listdir cid={cid}: count changed {total}->{cnt}")
        d = b.get("data")
        if not isinstance(d, list):
            raise RuntimeError(f"listdir cid={cid}: data is not a list")
        if len(d) > 500:
            raise RuntimeError(f"listdir cid={cid}: oversized page {len(d)}")
        if not d and len(out) < total:
            raise RuntimeError(
                f"listdir cid={cid}: empty page at off={off} fetched={len(out)} total={total}")
        for i in d:
            key = ("fid", str(i.get("fid"))) if i.get("fid") else \
                  ("cid", str(i.get("cid"))) if i.get("cid") else None
            if key is not None:
                if key in seen:
                    raise RuntimeError(f"listdir cid={cid}: duplicate row {key}")
                seen.add(key)
        out += d
        if len(out) > total:
            raise RuntimeError(f"listdir cid={cid}: fetched {len(out)} > count {total}")
        off += len(d)
    if len(out) != total:
        raise RuntimeError(f"listdir cid={cid}: fetched {len(out)} != count {total}")
    return out

def known_pickcodes():
    pcs = set()
    for root in MEDIA.values():
        for dp, _, files in os.walk(root):
            for f in files:
                if f.endswith(".strm"):
                    try:
                        m = re.search(r"/play115/([0-9a-z]+)/", open(os.path.join(dp, f)).read())
                        if m: pcs.add(m.group(1))
                    except OSError: pass
    return pcs

def filter_ignored(videos, state, where):
    """Drop user-ignored pickcodes (state ignored_pickcodes: pc -> info).
    For versions the user deleted locally but that may reappear on 115
    (e.g. recycle-bin restore): never re-scrape them."""
    ignored = set(state.get("ignored_pickcodes") or {})
    if not ignored:
        return videos
    kept = [v for v in videos if v.get("pc") not in ignored]
    dropped = len(videos) - len(kept)
    if dropped:
        log("ignored pickcodes skipped", dropped, "in", where)
    return kept

def media_folders():
    names = set()
    for root in MEDIA.values():
        if os.path.isdir(root): names.update(os.listdir(root))
    return names

def load_state():
    if os.path.exists(STATE): return json.load(open(STATE))
    return {"folders": {}, "baseline_done": False}

def save_state(s):
    # 0600: state holds pickcodes/queue metadata, treat as private.
    tmp = STATE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise
    os.replace(tmp, STATE)
    os.chmod(STATE, 0o600)

# ---------- TMDB scraping (only when key present) ----------
def tmdb_key():
    if os.path.exists(TMDB_KEY_FILE):
        k = open(TMDB_KEY_FILE).read().strip()
        if len(k) == 32: return k
    return None

_tmdb_opener = None
def tmdb_opener():
    """Opener for TMDB API + image.tmdb.org: via the configured proxy
    if the 0600 proxy file exists, else direct."""
    global _tmdb_opener
    if _tmdb_opener is None:
        proxy = ""
        if os.path.exists(TMDB_PROXY_FILE):
            proxy = open(TMDB_PROXY_FILE).read().strip()
        if proxy:
            _tmdb_opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        else:
            _tmdb_opener = _direct_opener
    return _tmdb_opener

def tmdb(path, key, **params):
    params.update(api_key=key, language="zh-CN")
    u = "https://api.themoviedb.org/3" + path + "?" + urllib.parse.urlencode(params)
    r = urllib.request.Request(u, headers={"User-Agent": UA})
    with tmdb_opener().open(r, timeout=30) as x: return json.loads(x.read())

def esc(s): return xu.escape(str(s or ""))

def safe_component(name):
    """One local path component from untrusted remote/TMDB text:
    separators and control chars become '_', '.'/'..' rejected."""
    n = re.sub(r"[/\\\x00-\x1f]", "_", str(name or "")).strip()
    if n in ("", ".", ".."):
        raise RuntimeError(f"unsafe path component: {name!r}")
    return n

def safe_join(root, *parts):
    """Join under root and verify the real path stays inside root
    (symlinks included); raise otherwise."""
    root_r = os.path.realpath(root)
    dest = os.path.realpath(os.path.join(root_r, *parts))
    if dest != root_r and not dest.startswith(root_r + os.sep):
        raise RuntimeError(f"path escapes media root: {dest}")
    return dest

def parse_title(folder):
    m = re.search(r"^(.*?)[\s\.\(（]*((?:19|20)\d{2})", folder)
    if m: return m.group(1).strip(" ._-"), int(m.group(2))
    name = re.sub(r"[\[\(（].*$", "", folder).strip()
    if "." in name:
        segs = [x.strip() for x in name.split(".") if x.strip()]
        cjk = [x for x in segs if re.search(r"[\u4e00-\u9fff]", x)]
        if cjk and len(cjk[0]) >= 2:
            name = cjk[0]
    return name, None

def download_clearlogo(kind, tmdb_id, dest, key):
    """Download clearlogo.png into dest, preferring a zh logo, en as
    fallback, language-neutral last. Within one language the highest
    vote_average / vote_count / width wins. zh candidates cannot be
    auto-distinguished simplified vs traditional; zh still beats en.
    An existing clearlogo.png is kept. Failure only logs: it must never
    block STRM creation for the item."""
    out = os.path.join(dest, "clearlogo.png")
    if os.path.exists(out):
        log("  clearlogo exists, keep", out)
        return
    try:
        imgs = tmdb(f"/{kind}/{tmdb_id}/images", key,
                    include_image_language="zh,en,null")
        logos = [l for l in imgs.get("logos") or []
                 if (l.get("file_path") or "").lower().endswith(".png")]
        chosen = None
        for lang in ("zh", "en", None):
            cands = [l for l in logos if l.get("iso_639_1") == lang]
            if cands:
                chosen = max(cands, key=lambda l: (l.get("vote_average") or 0,
                                                   l.get("vote_count") or 0,
                                                   l.get("width") or 0))
                break
        if not chosen:
            log("  clearlogo: no zh/en png logo on TMDB for", kind, tmdb_id)
            return
        u = "https://image.tmdb.org/t/p/original" + chosen["file_path"]
        r = urllib.request.Request(u, headers={"User-Agent": UA})
        with tmdb_opener().open(r, timeout=60) as x: data = x.read()
        with open(out, "wb") as f: f.write(data)
        log("  clearlogo", chosen.get("iso_639_1") or "null",
            len(data), "bytes ->", out)
        time.sleep(0.5)
    except Exception as e:
        log("  clearlogo FAILED (continuing):", type(e).__name__, e)

_play115_token = None
def play115_token():
    """Optional STRM auth token (env PLAY115_TOKEN, else 0600 file).
    Cached per run; empty string means play115 auth is off."""
    global _play115_token
    if _play115_token is None:
        _play115_token = os.environ.get("PLAY115_TOKEN", "").strip()
        if not _play115_token and os.path.exists(PLAY115_TOKEN_FILE):
            _play115_token = open(PLAY115_TOKEN_FILE).read().strip()
    return _play115_token

def scrape_folder(cat, folder_item, videos, key, kind_hint=None, bare=False,
                  dest_override=None):
    """videos: list of 115 file dicts. Writes STRM/NFO/poster into media dir.
    kind_hint ('movie'/'tv') overrides the category-based guess (inbox).
    bare=True: folder_item is a loose video file, so the local dest is
    the scraped title 「片名 (年份)」, not the raw filename (which would
    leave a .mp4-style suffix in the local folder name)."""
    is_movie = (kind_hint == "movie") if kind_hint else cat in MOVIE_CATS
    title, year = parse_title(folder_item["n"])
    kind = "movie" if is_movie else "tv"
    res = tmdb(f"/search/{kind}", key, query=title, **({"year": year} if year and is_movie else {}))
    hits = res.get("results") or []
    if not hits: raise RuntimeError(f"TMDB no match: {title}")
    hit = hits[0]
    if year:
        for h in hits:
            d = h.get("release_date") or h.get("first_air_date") or ""
            if d.startswith(str(year)): hit = h; break
    # TV: plain credits only lists a few leads; full cast is aggregate_credits.
    det = tmdb(f"/{kind}/{hit['id']}", key,
               append_to_response="credits" if is_movie else "credits,aggregate_credits")
    name = det.get("title") or det.get("name") or title
    date = det.get("release_date") or det.get("first_air_date") or ""
    yr = date[:4] or (str(year) if year else "")
    disp = safe_component(f"{name} ({yr})" if yr else name)
    dest_root = MEDIA["movies" if is_movie else "tvshows"]
    # Title folders mirror the 115 folder name; bare files use the
    # scraped title so episodes of one show share one local folder.
    # dest_override: reprocessing a renamed parked item reuses its
    # existing local folder instead of orphaning it with a duplicate.
    if dest_override:
        dest = os.path.realpath(dest_override)
        if not any(dest.startswith(os.path.realpath(r) + os.sep)
                   for r in MEDIA.values()):
            raise RuntimeError(f"dest_override outside media roots: {dest}")
    else:
        dest = safe_join(dest_root,
                         safe_component(disp if bare else folder_item["n"]))
    os.makedirs(dest, exist_ok=True)
    def actor_xml(cname, role=None, profile=None, typ=None):
        thumb = (f"<thumb>https://image.tmdb.org/t/p/original{esc(profile)}</thumb>"
                 if profile else "")
        return (f"  <actor><name>{esc(cname)}</name>"
                + (f"<role>{esc(role)}</role>" if role else "")
                + (f"<type>{typ}</type>" if typ else "") + thumb + "</actor>\n")
    agg_cast = (det.get("aggregate_credits") or {}).get("cast") or []
    if not is_movie and agg_cast:
        agg_cast = sorted(agg_cast,
                          key=lambda c: (-(c.get("total_episode_count") or 0),
                                         c.get("order", 999)))[:30]
        cast = "".join(
            actor_xml(c.get("name"),
                      " / ".join(r.get("character") for r in c.get("roles") or []
                                 if r.get("character")) or None,
                      c.get("profile_path"))
            for c in agg_cast)
    else:
        cast = "".join(
            actor_xml(c.get("name"), c.get("character"), c.get("profile_path"))
            for c in (det.get("credits", {}).get("cast") or [])[:15])
    # Directors / writers / creators (TV aggregate crew + plain credits crew).
    # Merge by name across both crew lists first: the same person can appear
    # once without a profile_path and again with one, and the thumb must win
    # (plain <director>/<credits> text alone leaves the person avatar-less).
    crew = ((det.get("aggregate_credits") or {}).get("crew") or []) + \
           ((det.get("credits") or {}).get("crew") or [])
    writer_jobs = ("Writer", "Creator", "Screenplay", "Story", "Teleplay",
                   "Novel", "Comic Book", "Characters", "Screenstory",
                   "Original Story")
    merged = {}  # name -> [type, profile_path], insertion ordered
    for c in crew:
        jobs = [c.get("job")] + [j.get("job") for j in c.get("jobs") or []]
        typ = ("Director" if "Director" in jobs else
               "Writer" if any(j in writer_jobs for j in jobs) else None)
        cname = c.get("name")
        if not typ or not cname:
            continue
        if cname in merged:
            if typ == "Director":
                merged[cname][0] = "Director"
            if not merged[cname][1] and c.get("profile_path"):
                merged[cname][1] = c.get("profile_path")
        else:
            merged[cname] = [typ, c.get("profile_path")]
    for c in det.get("created_by") or []:
        cname = c.get("name")
        if not cname:
            continue
        if cname in merged:
            if not merged[cname][1] and c.get("profile_path"):
                merged[cname][1] = c.get("profile_path")
        else:
            merged[cname] = ["Writer", c.get("profile_path")]
    # Cap directors and writers separately so a long director list (TV
    # aggregate crew) cannot starve the writers out of the NFO.
    crew_xml, counts = "", {"Director": 0, "Writer": 0}
    for cname, (typ, profile) in merged.items():
        if counts[typ] >= 10:
            continue
        counts[typ] += 1
        crew_xml += actor_xml(cname, None, profile, typ)
        if typ == "Director":
            crew_xml += f"  <director>{esc(cname)}</director>\n"
    cast += crew_xml
    genres = "".join(f"  <genre>{esc(g['name'])}</genre>\n" for g in det.get("genres") or [])
    common = (f"  <title>{esc(name)}</title>\n  <originaltitle>{esc(det.get('original_title') or det.get('original_name'))}</originaltitle>\n"
              f"  <tmdbid>{det['id']}</tmdbid>\n  <uniqueid type=\"tmdb\" default=\"true\">{det['id']}</uniqueid>\n"
              f"  <premiered>{esc(date)}</premiered>\n  <year>{esc(yr)}</year>\n  <plot>{esc(det.get('overview'))}</plot>\n{genres}{cast}")
    meta = []  # metadata filenames in dest to back-upload to 115
    if is_movie:
        # Same rule as tvshow.nfo below: never overwrite an existing
        # movie NFO (manual edits, e.g. avatar thumbs / added genres,
        # would be clobbered by a full-rescan re-scrape). Only a
        # missing/empty file gets written; either way it stays in meta
        # so manual edits still back-upload to 115.
        movie_nfo = os.path.join(dest, disp + ".nfo")
        if os.path.isfile(movie_nfo) and os.path.getsize(movie_nfo) > 0:
            log("  movie nfo exists, keep (no overwrite)", movie_nfo)
        else:
            with open(movie_nfo, "w") as f:
                f.write(f"<?xml version='1.0' encoding='utf-8'?>\n<movie>\n{common}</movie>\n")
        meta.append(disp + ".nfo")
    else:
        # Never overwrite an existing tvshow.nfo: manual edits live there
        # (e.g. hand-added actor thumbs TMDB lacks),
        # and the 6h full-rescan fallback re-scrapes already-ingested
        # shows, which used to clobber them. Only a missing/empty file
        # (first scrape, or a truncated leftover) gets written. The file
        # stays in meta either way so manual edits still back-upload.
        tv_nfo = os.path.join(dest, "tvshow.nfo")
        if os.path.isfile(tv_nfo) and os.path.getsize(tv_nfo) > 0:
            log("  tvshow.nfo exists, keep (no overwrite)", dest)
        else:
            with open(tv_nfo, "w") as f:
                f.write(f"<?xml version='1.0' encoding='utf-8'?>\n<tvshow>\n{common}</tvshow>\n")
        meta.append("tvshow.nfo")
    for img, fn in ((det.get("poster_path"), "poster.jpg"), (det.get("backdrop_path"), "fanart.jpg")):
        # Never re-download over an existing poster/fanart: a manually
        # chosen (e.g. simplified-Chinese) image would be clobbered by
        # a full-rescan re-scrape. Existing non-empty file is kept and
        # still queued in meta so it back-uploads to 115. Only a
        # missing/empty file is downloaded; no TMDB image (or an empty
        # download) writes nothing, so a later scrape can still fill it.
        path = os.path.join(dest, fn)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            log(" ", fn, "exists, keep (no overwrite)", dest)
            meta.append(fn)
        elif img:
            u = "https://image.tmdb.org/t/p/original" + img
            r = urllib.request.Request(u, headers={"User-Agent": UA})
            with tmdb_opener().open(r, timeout=60) as x: data = x.read()
            if data:
                with open(path, "wb") as f: f.write(data)
                meta.append(fn)
            else:
                log(" ", fn, "download empty, skip (no empty file)", dest)
            time.sleep(0.5)
    download_clearlogo(kind, det["id"], dest, key)
    if os.path.exists(os.path.join(dest, "clearlogo.png")):
        meta.append("clearlogo.png")
    made = 0
    refreshed = 0
    ep_info = []  # (season, episode, base) for thumbs / season posters
    for v in videos:
        fn = v["n"]
        if is_movie:
            base = disp
        else:
            # Episode identity: S01E01, 第1集, or bare E01/EP01 (season 1
            # assumed; files named like ...2018.E01... exist,
            # which the SxxExx-only pattern missed, silently skipping
            # episode NFO season/episode tags, thumbs and season poster).
            m = re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", fn)
            if m:
                base = f"{disp} S{int(m.group(1)):02d}E{int(m.group(2)):02d}"
            else:
                m = (re.search(r"第\s*(\d+)\s*集", fn)
                     or re.search(r"(?<![A-Za-z0-9])[Ee][Pp]?\.?\s?(\d{1,3})(?!\d)", fn))
                if m: base = f"{disp} S01E{int(m.group(1)):02d}"
                else:
                    base = safe_component(f"{disp} {os.path.splitext(fn)[0]}")
                    log("  WARNING no episode number parsed from", fn,
                        "- thumbs/season poster will skip this file")
            ep_nfo = os.path.join(dest, base + ".nfo")
            if not os.path.exists(ep_nfo):
                sm = re.search(r"S(\d+)E(\d+)$", base)
                with open(ep_nfo, "w") as f:
                    f.write("<?xml version='1.0' encoding='utf-8'?>\n<episodedetails>\n"
                            f"  <title>{esc(base)}</title>\n"
                            + (f"  <season>{int(sm.group(1))}</season>\n  <episode>{int(sm.group(2))}</episode>\n" if sm else "")
                            + cast
                            + "</episodedetails>\n")
            meta.append(base + ".nfo")
            sm = re.search(r"S(\d+)E(\d+)$", base)
            if sm:
                ep_info.append((int(sm.group(1)), int(sm.group(2)), base))
        strm = os.path.join(dest, base + ".strm")
        url = ("http://192.168.1.10:12366"  # TODO 改成你 play115 机器的局域网 IP
               "/play115/{pc}/{fid}/{sha}/{size}/{name}").format(
            pc=v["pc"], fid=v.get("fid", ""), sha=(v.get("sha") or "").upper(),
            size=v.get("s", 0), name=urllib.parse.quote(fn))
        token = play115_token()
        if token:  # play115 query auth; must match play115-proxy.py
            url += "?token=" + urllib.parse.quote(token, safe="")
        if os.path.exists(strm):
            # Existing STRM is not proof of a current pickcode: 115 can
            # rotate pickcodes in place.
            # The changed pickcode lands here as a "new video" (not in
            # known_pc); skipping on file existence left the STRM
            # pointing at the dead pickcode forever (strm+ 0 every run).
            try:
                if open(strm).read() == url: continue
            except OSError:
                pass
            with open(strm, "w") as f: f.write(url)
            refreshed += 1
            log("  strm refreshed (pickcode changed)", base + ".strm")
            continue
        with open(strm, "w") as f: f.write(url)
        made += 1
    if not is_movie and ep_info:
        meta += download_season_posters(det, dest, {s for s, _, _ in ep_info})
        meta += download_episode_thumbs(det["id"], dest, ep_info, key)
    elif not is_movie:
        log("  WARNING no ep_info for", folder_item["n"],
            "- episode thumbs/season poster skipped")
    log("scraped", cat, folder_item["n"], "->", disp, "tmdb", det["id"],
        "strm+", made, "strm refreshed", refreshed)
    info = {"kind": kind, "tmdb_id": det["id"], "name": name,
            "genre_ids": [g.get("id") for g in det.get("genres") or []],
            "genre_names": [g.get("name") for g in det.get("genres") or []],
            "original_language": det.get("original_language"),
            "origin_country": sorted(set(det.get("origin_country") or [])),
            "countries": sorted(set(det.get("origin_country") or [])
                                | {c.get("iso_3166_1") for c in
                                   det.get("production_countries") or []} - {None}),
            "networks": [n.get("name") for n in det.get("networks") or []]}
    return {"made": made, "refreshed": refreshed, "dest": dest,
            "meta": meta, "info": info, "disp": disp}

def download_season_posters(det, dest, seasons):
    """seasonNN-poster.jpg for seasons present in this scrape, if TMDB
    has one and it is not already on disk. Failure only logs."""
    out = []
    by_num = {s.get("season_number"): s for s in det.get("seasons") or []}
    for sn in sorted(seasons):
        fn = "season-specials-poster.jpg" if sn == 0 else f"season{sn:02d}-poster.jpg"
        path = os.path.join(dest, fn)
        if os.path.exists(path):
            out.append(fn)
            continue
        img = (by_num.get(sn) or {}).get("poster_path")
        if not img:
            log("  season poster skip (TMDB no poster) season", sn)
            continue
        try:
            u = "https://image.tmdb.org/t/p/original" + img
            r = urllib.request.Request(u, headers={"User-Agent": UA})
            with tmdb_opener().open(r, timeout=60) as x: data = x.read()
            with open(path, "wb") as f: f.write(data)
            out.append(fn)
            log("  season poster", fn, len(data), "bytes")
            time.sleep(0.5)
        except Exception as e:
            log("  season poster FAILED (continuing):", fn, type(e).__name__, e)
    return out

def download_episode_thumbs(tmdb_id, dest, ep_info, key):
    """<base>-thumb.jpg from TMDB season stills (w780). No still = skip
    and log; never substitute a fanart crop. Failure only logs."""
    out = []
    by_season = {}
    for sn, en, base in ep_info:
        by_season.setdefault(sn, []).append((en, base))
    for sn, eps in sorted(by_season.items()):
        want = [(en, base) for en, base in eps
                if not os.path.exists(os.path.join(dest, base + "-thumb.jpg"))]
        for en, base in eps:
            if os.path.exists(os.path.join(dest, base + "-thumb.jpg")):
                out.append(base + "-thumb.jpg")
        if not want:
            continue
        try:
            sdet = tmdb(f"/tv/{tmdb_id}/season/{sn}", key)
        except Exception as e:
            log("  thumbs season", sn, "FAILED (continuing):", type(e).__name__, e)
            continue
        stills = {e.get("episode_number"): e.get("still_path")
                  for e in sdet.get("episodes") or []}
        for en, base in want:
            still = stills.get(en)
            if not still:
                log("  thumb skip (TMDB no still)", base)
                continue
            try:
                u = "https://image.tmdb.org/t/p/w780" + still
                r = urllib.request.Request(u, headers={"User-Agent": UA})
                with tmdb_opener().open(r, timeout=60) as x: data = x.read()
                with open(os.path.join(dest, base + "-thumb.jpg"), "wb") as f:
                    f.write(data)
                out.append(base + "-thumb.jpg")
                time.sleep(0.5)
            except Exception as e:
                log("  thumb FAILED (continuing):", base, type(e).__name__, e)
    log("  episode thumbs ready", len(out), "of", len(ep_info))
    return out

# ---------- metadata back-upload to 115 ----------
# Metadata back-upload machinery. py115 is a runtime dependency
# installed by the user into /opt/inc115/vendor (pip --target, see
# README step 5); it is not part of this repository.
if os.path.isdir("/opt/inc115/vendor") and "/opt/inc115/vendor" not in sys.path:
    sys.path.insert(0, "/opt/inc115/vendor")

META_EXT = (".nfo", ".jpg", ".png")
_up_cp = None

def _up_common_params():
    global _up_cp, CK
    if _up_cp is None:
        from py115.lowlevel.types.common import CommonParams
        if CK is None: CK = cookie_header()
        req = urllib.request.Request("https://proapi.115.com/app/uploadinfo",
                                     headers={"Cookie": CK, "User-Agent": UA})
        try:
            with _direct_opener.open(req, timeout=20) as resp:
                info = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                raise LimitError(f"uploadinfo HTTP {e.code}")
            raise
        _up_cp = CommonParams("27.0.6.5")
        _up_cp.set_user_info(user_id=str(info["user_id"]),
                             user_key=info["userkey"])
    return _up_cp

def _up_call(spec):
    from py115._internal.crypto.ec115 import Cipher
    ecc = Cipher()
    payload = spec.payload()
    url = spec.url
    headers = {"Cookie": CK, "User-Agent": UA + " 115Browser/27.0.6.5"}
    data = None
    if payload is not None:
        headers["Content-Type"] = payload.mime_type
        data = payload.content
    if spec.use_ec:
        url += "?k_ec=" + urllib.parse.quote(ecc.encode_token())
        if data is not None:
            data = ecc.encode(data)
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with _direct_opener.open(req, timeout=30) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            raise LimitError(f"upload api HTTP {e.code}")
        raise
    if spec.use_ec:
        body = ecc.decode(body)
    return spec.parse_result(body)

_CTYPE = {".png": "image/png", ".jpg": "image/jpeg", ".nfo": "text/xml"}

def upload_one(local, parent_cid, name, size, sha1):
    """Rapid-upload or OSS PUT. Returns 'rapid' or 'oss'."""
    from py115.lowlevel.api.upload import UploadInitApi, UploadTokenApi
    from py115.lowlevel.types.upload import (UploadInitOssResult,
                                             UploadInitDoneResult,
                                             UploadInitSignResult)
    from py115._internal import oss as ossutil
    cp = _up_common_params()
    with open(local, "rb") as fp:
        spec = UploadInitApi(cp, parent_cid, name, size, sha1)
        result = _up_call(spec)
        while isinstance(result, UploadInitSignResult):
            start, end = [int(x) for x in result.sign_range.split("-")]
            fp.seek(start)
            chunk = fp.read(end - start + 1)
            spec.update_token(sign_key=result.sign_key,
                              sign_value=hashlib.sha1(chunk).hexdigest().upper())
            result = _up_call(spec)
    if isinstance(result, UploadInitDoneResult):
        return "rapid"
    if not isinstance(result, UploadInitOssResult):
        raise RuntimeError(f"unexpected init result {type(result).__name__}")
    token = _up_call(UploadTokenApi())
    ctype = _CTYPE.get(os.path.splitext(name)[1].lower(),
                       "application/octet-stream")
    callback = ossutil.encode_header_value(
        ossutil.replace_callback_sha1(result.callback, sha1))
    callback_var = ossutil.encode_header_value(result.callback_var)
    body = open(local, "rb").read()
    date = email.utils.formatdate(usegmt=True)
    headers = {"Date": date, "Content-Type": ctype,
               "x-oss-security-token": token.security_token,
               "x-oss-callback": callback, "x-oss-callback-var": callback_var}
    canon = "".join(f"{k.lower()}:{v}\n" for k, v in sorted(headers.items())
                    if k.lower().startswith("x-oss-"))
    sts = f"PUT\n\n{ctype}\n{date}\n{canon}/{result.bucket}/{result.object}"
    sig = base64.b64encode(hmac.new(token.access_key_secret.encode(),
                                    sts.encode(), hashlib.sha1).digest()).decode()
    headers["Authorization"] = f"OSS {token.access_key_id}:{sig}"
    ep = ossutil.ENDPOINT.replace("https://", "").replace("http://", "")
    req = urllib.request.Request(f"https://{result.bucket}.{ep}/{result.object}",
                                 data=body, headers=headers, method="PUT")
    try:
        with _direct_opener.open(req, timeout=120) as resp:
            resp.read()
            # 203 = OSS callback success variant; listing verify still gates
            if resp.status not in (200, 201, 203):
                raise RuntimeError(f"OSS PUT status {resp.status}")
    except urllib.error.HTTPError as e:
        # Capture the OSS error body (XML Code/Message, no secrets) so a
        # 403 is diagnosable from the log instead of a bare status.
        try:
            detail = e.read().decode("utf-8", "replace")[:500].replace("\n", " ")
        except Exception:
            detail = ""
        if e.code in (401, 403, 429):
            raise LimitError(f"OSS PUT HTTP {e.code} {detail}")
        raise RuntimeError(f"OSS PUT HTTP {e.code} {detail}")
    return "oss"

def delete_fids(fids):
    global CK
    if CK is None: CK = cookie_header()
    form = {f"fid[{i}]": fid for i, fid in enumerate(fids)}
    form["ignore_warn"] = "1"
    req = urllib.request.Request(
        "https://webapi.115.com/rb/delete",
        data=urllib.parse.urlencode(form).encode(),
        headers={"Cookie": CK, "User-Agent": UA, "Referer": "https://115.com/",
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with _direct_opener.open(req, timeout=30) as resp:
            b = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            raise LimitError(f"rb/delete HTTP {e.code}")
        raise
    time.sleep(1.0)
    return b

def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()

def enqueue_backupload(state, top, parent_cid, dest, meta_names):
    """Queue scraped metadata for back-upload. Idempotent: same local
    file + same sha1 already done or already pending is skipped."""
    done = state.setdefault("backuploaded", {})
    pending = state.setdefault("backupload_pending", [])
    queued = 0
    for name in dict.fromkeys(meta_names):  # dedupe, keep order
        if not name.lower().endswith(META_EXT):
            continue
        if name != os.path.basename(name) or name in (".", ".."):
            continue  # metadata names are plain filenames, never paths
        local = safe_join(dest, name)
        if not os.path.isfile(local):
            continue
        size = os.path.getsize(local)
        sha1 = sha1_of(local)
        if done.get(local) == sha1:
            continue
        if any(p["local"] == local and p["sha1"] == sha1 for p in pending):
            continue
        pending[:] = [p for p in pending if p["local"] != local]
        pending.append({"local": local, "name": name, "top": top,
                        "parent_cid": str(parent_cid), "size": size,
                        "sha1": sha1, "status": "pending", "attempts": 0})
        queued += 1
    if queued:
        log("backupload queued", queued, "files for", top)
        save_state(state)
    return queued

def local_dest_for(cat, name):
    """Existing local title folder for a 115 folder name, or None.
    Category kind picks the preferred root; the other root is checked
    too (manual classification may not match the category guess)."""
    roots = ([MEDIA["movies"], MEDIA["tvshows"]] if cat in MOVIE_CATS
             else [MEDIA["tvshows"], MEDIA["movies"]])
    for root in roots:
        dest = os.path.join(root, name)
        if os.path.isdir(dest):
            return dest
    return None

def local_meta_names(dest):
    """Metadata filenames present in a local title folder (top level),
    for back-upload compensation when state never recorded them."""
    try:
        return sorted(f for f in os.listdir(dest)
                      if f.lower().endswith(META_EXT)
                      and os.path.isfile(os.path.join(dest, f)))
    except OSError:
        return []

def process_backupload(state, quiet_backoff=False):
    """Drain the pending queue, grouped by 115 folder. Listing first:
    a copy already landed with matching sha1 is done without re-upload
    (VERIFY-FAIL / interrupted runs reconcile, never duplicate).
    Limit errors stop back-upload only, with 1h backoff."""
    pending = state.get("backupload_pending") or []
    if not pending:
        return
    if os.path.exists(BACKUPLOAD_PAUSED_FILE):
        # User-paused (115 upload outage): keep pending, zero requests.
        # Log at most hourly so 2-minute inbox runs do not spam the log.
        now = int(time.time())
        if now - state.get("backupload_paused_logged_at", 0) >= 3600:
            state["backupload_paused_logged_at"] = now
            log("backupload paused (user), pending", len(pending), "kept")
        return
    if int(time.time()) < state.get("backupload_next_try", 0):
        if not quiet_backoff:  # 2-minute inbox runs stay silent in backoff
            log("backupload pending", len(pending), "- in backoff, skip")
        return
    done = state.setdefault("backuploaded", {})
    groups = {}
    for p in pending:
        groups.setdefault(p["parent_cid"], []).append(p)
    try:
        for parent_cid, group in groups.items():
            items = listdir(parent_cid)
            by_name = {}
            for i in items:
                if str(i.get("fc")) != "0":
                    by_name.setdefault(i.get("n"), []).append(i)
            def landed(p):
                return [c for c in by_name.get(p["name"], [])
                        if str(c.get("sha") or "").upper() == p["sha1"]
                        and int(c.get("s") or -1) == p["size"]]
            to_upload = []
            for p in group:
                if landed(p):
                    p["status"] = "verified"
                elif not os.path.isfile(p["local"]) or \
                        os.path.getsize(p["local"]) != p["size"]:
                    log("backupload skip (local changed/missing)", p["local"])
                    p["status"] = "dropped"
                else:
                    to_upload.append(p)
            for p in to_upload:
                mode = upload_one(p["local"], parent_cid, p["name"],
                                  p["size"], p["sha1"])
                p["status"] = "uploaded-unverified"
                p["attempts"] = p.get("attempts", 0) + 1
                log("backupload UP", mode, p["top"] + "/" + p["name"],
                    "size", p["size"])
                save_state(state)
                time.sleep(2.0)
            if to_upload:
                time.sleep(1)
                items = listdir(parent_cid)
                by_name = {}
                for i in items:
                    if str(i.get("fc")) != "0":
                        by_name.setdefault(i.get("n"), []).append(i)
            old_fids = []
            for p in group:
                if p["status"] == "dropped":
                    continue
                match = landed(p)
                if not match:
                    # Did not land: keep pending, reconcile by listing
                    # next run before any re-upload. Never delete old.
                    p["status"] = "verify-fail"
                    log("backupload VERIFY-FAIL (kept pending)",
                        p["top"] + "/" + p["name"])
                    continue
                p["status"] = "verified"
                new_fid = str(match[0].get("fid"))
                for c in by_name.get(p["name"], []):
                    if str(c.get("fid")) != new_fid and \
                            p["name"].lower().endswith(META_EXT):
                        old_fids.append(str(c.get("fid")))
            save_state(state)
            if old_fids:
                present = {str(i.get("fid")): i.get("n") for i in items
                           if str(i.get("fc")) != "0"}
                to_del = [f for f in dict.fromkeys(old_fids)
                          if f in present
                          and (present[f] or "").lower().endswith(META_EXT)]
                for i in range(0, len(to_del), 100):
                    resp = delete_fids(to_del[i:i + 100])
                    if not resp.get("state"):
                        raise RuntimeError("rb/delete state=false")
                    log("backupload DEL old n", len(to_del[i:i + 100]))
                    time.sleep(1)
                time.sleep(1)
                items2 = listdir(parent_cid)
                fids2 = {str(i.get("fid")) for i in items2
                         if str(i.get("fc")) != "0"}
                if any(f in fids2 for f in to_del):
                    raise RuntimeError("delete verify fail")
                for p in group:
                    if p["status"] == "verified":
                        match = [c for c in items2
                                 if c.get("n") == p["name"]
                                 and str(c.get("sha") or "").upper() == p["sha1"]]
                        if not match:
                            p["status"] = "verify-fail"
                            log("backupload new copy gone after delete",
                                p["top"] + "/" + p["name"])
            keep = []
            for p in group:
                if p["status"] == "verified":
                    done[p["local"]] = p["sha1"]
                elif p["status"] != "dropped":
                    keep.append(p)
            state["backupload_pending"] = \
                [p for p in state["backupload_pending"] if p not in group] + keep
            if any(p["status"] == "verify-fail" for p in keep):
                state["backupload_next_try"] = int(time.time()) + 1800
            save_state(state)
            log("backupload group done", group[0]["top"],
                "pending left", len(state["backupload_pending"]))
    except LimitError as e:
        state["backupload_next_try"] = int(time.time()) + 3600
        save_state(state)
        log("backupload STOP (115 limit/auth, retry in 1h):", e)
    except Exception as e:
        state["backupload_next_try"] = int(time.time()) + 1800
        save_state(state)
        log("backupload ERROR (retry in 30min):", type(e).__name__, e)

def collect_videos(cid, depth=0):
    """List one title folder (recursive, depth<=3), return video file dicts."""
    out = []
    for i in listdir(cid):
        if str(i.get("fc")) == "0":
            if depth < 3: out += collect_videos(i["cid"], depth + 1)
        elif os.path.splitext(i["n"])[1].lower() in VIDEO_EXT:
            out.append(i)
    return out

FULL_SWEEP_SEC = 6 * 3600  # safety-net full sweep interval
PARENT_CID = "REPLACE_WITH_YOUR_CID"  # 影视库 parent folder

def category_stat(cid=None):
    """One request: real file/folder counts of a folder via
    category/get (the files listing returns fc=0 / no size for folders).
    size is a coarse string like "16.1TB" - not a usable signal alone."""
    global CK
    if CK is None: CK = cookie_header()
    u = "https://webapi.115.com/category/get?cid=" + str(cid or PARENT_CID)
    r = urllib.request.Request(u, headers={"Cookie": CK, "User-Agent": UA,
                                           "Referer": "https://115.com/"})
    try:
        with _direct_opener.open(r, timeout=30) as x: b = json.loads(x.read())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429): raise LimitError(f"115 HTTP {e.code} category/get")
        raise
    if not b.get("state"):
        raise LimitError(f"115 category/get state=false err={b.get('error') or b.get('msg')}")
    time.sleep(1.0)  # serial, low frequency
    return {"count": int(b["count"]), "folder_count": int(b["folder_count"])}

def probe_cat(cid):
    """One small request: total count + newest item of a category.
    Sorted user_ptime desc, so data[0] is the most recently updated
    title folder; any add/change inside the category moves it."""
    b = api115(cid, limit=1)
    d = b.get("data") or []
    top = d[0] if d else {}
    return {"count": b.get("count"), "top": top.get("n"), "tu": top.get("tu")}

def snapshot_from_listing(items):
    top = items[0] if items else {}
    return {"count": len(items), "top": top.get("n"), "tu": top.get("tu")}

# ---------- 「未刮」 inbox ----------
# Classification mapping into the 9 categories:
#   纪录片   genre Documentary(99), movie or TV
#   综艺     TV genre Reality(10764)/Talk(10767)
#   动漫     TV genre Animation(16) (animated MOVIES follow the
#            movie rule instead)
#   TVB 剧集 ALL HK TV dramas (港剧统一放进 TVB):
#            TMDB network TVB, OR origin_country contains HK, OR
#            original_language cn (Cantonese), OR (origin_country empty
#            and production countries contain HK with zh/cn language).
#            Mainland/Taiwan TV never lands here: origin CN/TW without
#            HK stays out even if HK is a co-producer in
#            production_countries.
#   台剧     Taiwan TV dramas:
#            origin_country contains TW (without CN), OR
#            (origin_country empty and production countries contain TW
#            with zh language and no CN). Taiwan MOVIES follow the
#            movie rule instead (国语电影), never 台剧.
#   国语电影 movie original_language zh/cn or origin CN/HK/TW
#            (HK/TW films live here, NOT in TVB/台剧)
#   电影     other movies
#   国语电视剧 TV zh + CN origin; zh without CN/HK/TW -> park
#   电视剧   other TV
# Decision order: documentary > reality/talk > animation > TVB/HK-TV >
# Taiwan TV > movie rules > mainland TV > park ambiguous zh TV > other TV.
def classify_inbox(info):
    genres = set(info.get("genre_ids") or [])
    lang = info.get("original_language")
    origin = set(info.get("origin_country") or [])
    countries = set(info.get("countries") or [])
    networks = " ".join(n or "" for n in info.get("networks") or []).lower()
    if 99 in genres:
        return "纪录片", "genre documentary"
    if info["kind"] == "tv" and genres & {10764, 10767}:
        return "综艺", "genre reality/talk"
    if info["kind"] == "tv" and 16 in genres:
        return "动漫", "tv animation"
    if info["kind"] == "tv" and ("tvb" in networks
                                 or "television broadcasts" in networks):
        return "TVB 剧集", "network TVB"
    if info["kind"] == "tv" and ("HK" in origin or lang == "cn"
                                 or (not origin and "HK" in countries
                                     and lang in ("zh", "cn"))):
        return "TVB 剧集", (f"hk drama lang={lang} origin={sorted(origin)} "
                            f"countries={sorted(countries)}")
    if info["kind"] == "tv" and (("TW" in origin and "CN" not in origin)
                                 or (not origin and "TW" in countries
                                     and "CN" not in countries
                                     and lang == "zh")):
        return "台剧", (f"tw drama lang={lang} origin={sorted(origin)} "
                        f"countries={sorted(countries)}")
    if info["kind"] == "movie":
        if lang in ("zh", "cn") or countries & {"CN", "HK", "TW"}:
            return "国语电影", f"movie lang={lang} countries={sorted(countries)}"
        return "电影", f"movie lang={lang} countries={sorted(countries)}"
    if lang == "zh" and "CN" in countries:
        return "国语电视剧", "tv zh CN"
    if lang == "zh":
        return None, f"华语剧细分不准 lang=zh countries={sorted(countries)}"
    return "电视剧", f"tv lang={lang} countries={sorted(countries)}"

def move_115(fid, target_cid):
    """Move folder(s)/file(s) (webapi files/move, py115 FileMoveApi
    spec; fid may be one id or a list). Raises LimitError on
    401/403/429, RuntimeError on state=false."""
    global CK
    if CK is None: CK = cookie_header()
    fids = fid if isinstance(fid, (list, tuple)) else [fid]
    form = {"pid": str(target_cid), "ignore_warn": "1"}
    for i, f in enumerate(fids):
        form[f"fid[{i}]"] = str(f)
    req = urllib.request.Request(
        "https://webapi.115.com/files/move",
        data=urllib.parse.urlencode(form).encode(),
        headers={"Cookie": CK, "User-Agent": UA, "Referer": "https://115.com/",
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with _direct_opener.open(req, timeout=30) as resp:
            b = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            raise LimitError(f"files/move HTTP {e.code}")
        raise
    time.sleep(1.0)
    if not b.get("state"):
        raise RuntimeError(f"files/move state=false err={b.get('error') or b.get('msg')}")
    return b

def create_folder_115(parent_cid, name):
    """Create a folder (webapi files/add, py115 DirMakeApi spec:
    pid + cname -> file_id). Raises LimitError on 401/403/429,
    RuntimeError on state=false / missing file_id."""
    global CK
    if CK is None: CK = cookie_header()
    form = {"pid": str(parent_cid), "cname": name}
    req = urllib.request.Request(
        "https://webapi.115.com/files/add",
        data=urllib.parse.urlencode(form).encode(),
        headers={"Cookie": CK, "User-Agent": UA, "Referer": "https://115.com/",
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with _direct_opener.open(req, timeout=30) as resp:
            b = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            raise LimitError(f"files/add HTTP {e.code}")
        raise
    time.sleep(1.0)
    if not b.get("state") or not b.get("file_id"):
        raise RuntimeError(f"files/add state=false err={b.get('error') or b.get('msg')}")
    return str(b["file_id"])

def ensure_title_folder(cat, disp):
    """cid of the 「片名 (年份)」 subfolder inside category cat,
    creating it if absent. Listing first: an existing same-name
    folder is reused (bare episodes of one show merge into it, and a
    retry after a failed move finds the folder it already created
    instead of making a duplicate). Creation is verified by listing.
    Returns (cid, tu_or_None)."""
    for i in listdir(CATS[cat]):
        if str(i.get("fc")) == "0" and i.get("n") == disp:
            return str(i["cid"]), i.get("tu")
    cid = create_folder_115(CATS[cat], disp)
    log("inbox created title folder", cat + "/" + disp, "cid", cid)
    for i in listdir(CATS[cat]):
        if str(i.get("fc")) == "0" and str(i.get("cid")) == cid:
            return cid, i.get("tu")
    raise RuntimeError(f"files/add verify: {disp} not in {cat} listing")

def jellyfin_notify(dest):
    """Ask Jellyfin to scan just this folder (realtime monitor is off).
    Temp API key inserted into jellyfin.db, used once, deleted - same
    pattern as the one-off refresh scripts. Deletion is VERIFIED by
    re-querying ApiKeys; a key that survives (or a stale key left by a
    crashed run) raises a grep-able ALERT log line, since a leaked
    temp key is a live Jellyfin credential. Failure only logs."""
    path = dest.replace("/opt/jellyfin/media", "/media", 1)
    token = secrets.token_hex(16)
    db = JELLYFIN_DB
    key_id = None
    try:
        con = sqlite3.connect(db, timeout=30)
        try:
            # flock guarantees no concurrent inc115, so any pre-existing
            # inc115-notify key is a leak from a crashed/killed run.
            stale = con.execute(
                "DELETE FROM ApiKeys WHERE Name='inc115-notify'").rowcount
            if stale:
                log("  ALERT jellyfin stale temp key(s) cleaned:", stale)
            cur = con.execute(
                "INSERT INTO ApiKeys (DateCreated, DateLastActivity, Name, AccessToken) "
                "VALUES (datetime('now'), datetime('now'), 'inc115-notify', ?)", (token,))
            key_id = cur.lastrowid
            con.commit()
        finally:
            con.close()
        body = json.dumps({"Updates": [{"Path": path, "UpdateType": "Created"}]}).encode()
        req = urllib.request.Request(
            "http://127.0.0.1:8096/Library/Media/Updated", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f'MediaBrowser Token="{token}"'})
        with _direct_opener.open(req, timeout=30) as resp:
            log("  jellyfin notify", path, "HTTP", resp.status)
    except Exception as e:
        log("  jellyfin notify FAILED (continuing):", type(e).__name__, e)
    finally:
        # Delete by id AND token (covers insert-succeeded/commit-failed),
        # then verify absence; retry once before alerting.
        for attempt in (1, 2):
            try:
                con = sqlite3.connect(db, timeout=30)
                try:
                    con.execute(
                        "DELETE FROM ApiKeys WHERE Id=? OR AccessToken=?",
                        (key_id, token))
                    con.commit()
                    left = con.execute(
                        "SELECT COUNT(*) FROM ApiKeys "
                        "WHERE Id=? OR AccessToken=?",
                        (key_id, token)).fetchone()[0]
                finally:
                    con.close()
            except Exception as e:
                left = -1
                log("  jellyfin temp key delete FAILED (attempt", attempt,
                    "):", type(e).__name__, e)
            if left == 0:
                break
            if attempt == 2:
                log("  ALERT jellyfin temp key NOT deleted (rows left",
                    left, "key_id", key_id,
                    ") - revoke it in Jellyfin dashboard/API keys NOW")

_EP_RE = re.compile(r"[Ss]\d{1,2}[Ee]\d{1,3}|第\s*\d+\s*集|(?<![A-Za-z0-9])[Ee][Pp]?\.?\s?\d{1,3}(?!\d)")

def park_inbox(state, iid, entry, retry_sec=PARKED_RETRY_SEC):
    """Park an inbox item WITH a retry_after deadline: every parked
    item is periodically re-listed/re-checked even if the inbox stat
    never changes, so a rename or a TMDB-side fix is picked up instead
    of the item being skipped forever. Returns the stored entry."""
    entry = dict(entry)
    entry["retry_after"] = int(time.time()) + retry_sec
    state.setdefault("inbox_parked", {})[iid] = entry
    return entry

def inbox_check(state):
    """2-minute inbox detection: 1 category/get request when empty or
    unchanged. Returns 'limit' if 115 limited us (backoff set), else None."""
    now = int(time.time())
    if now < state.get("inbox_backoff_until", 0):
        return None  # silent during backoff, zero requests
    try:
        stat = category_stat(INBOX_CID)
    except LimitError as e:
        state["inbox_backoff_until"] = now + 3600
        save_state(state)
        log("inbox STOP (115 limit/auth, detection backoff 1h):", e)
        return "limit"
    parked = state.setdefault("inbox_parked", {})
    scraped = state.setdefault("inbox_scraped", {})  # move pending, no rescrape
    # Legacy parked entries (pre-retry_after) were skipped forever when
    # tu/count matched. Arm them due-now: one re-list/re-check, then
    # every park path below re-arms a future retry_after.
    legacy = [v for v in parked.values() if not v.get("retry_after")]
    if legacy:
        for v in legacy:
            v["retry_after"] = now
        save_state(state)
        log("inbox parked legacy entries armed for recheck:", len(legacy))
    move_due = [cid for cid, v in scraped.items() if now >= v.get("next_try", 0)]
    retry_due = any(v.get("retry_after") and now >= v["retry_after"]
                    for v in parked.values())
    if stat["count"] == 0 and not move_due:
        if state.get("inbox_stat", {}).get("count") != 0:
            log("inbox empty", stat)
        if parked and retry_due:
            # Parked items vanished from the inbox (manually classified
            # or deleted). Keep the entries for the main sweep's
            # compensation (it pops them by cid); just re-arm so this
            # branch does not spin, and let absent-cleanup age them out.
            for v in parked.values():
                v["retry_after"] = now + PARKED_RETRY_SEC
                v.setdefault("absent_since", now)
            log("inbox empty but parked entries kept for compensation:",
                len(parked))
        state["inbox_stat"] = stat
        save_state(state)
        return None
    # count==0 but moves pending: fall through, retry moves first;
    # the listing loop below then simply finds nothing new.
    if stat == state.get("inbox_stat") and not move_due and not retry_due:
        return None  # parked items sitting unchanged; already logged
    log("inbox check", stat, "parked", len(parked), "move-pending", len(scraped))
    key = tmdb_key()
    known_pc = None
    try:
        # Retry pending moves first (no rescrape; pickcodes already known).
        for cid in move_due:
            v = scraped[cid]
            try:
                if v.get("is_folder"):
                    dest_cid = CATS[v["target"]]
                else:
                    # Bare file: into its title subfolder. dest_cid was
                    # stored when the folder was created; ensure_* also
                    # finds it by name, so a retry never duplicates it.
                    dest_cid = v.get("dest_cid")
                    if not dest_cid:
                        dest_cid, v["dest_tu"] = ensure_title_folder(
                            v["target"], v["disp"])
                        v["dest_cid"] = dest_cid
                        save_state(state)
                move_115(cid, dest_cid)
                landed = any(str(i.get("cid")) == cid or str(i.get("fid")) == cid
                             for i in listdir(dest_cid))
                if not landed:
                    raise RuntimeError("move verify: not in target listing")
                log("inbox moved (retry)", v["name"], "->", v["target"],
                    "" if v.get("is_folder") else "/" + v.get("disp", ""))
                if v.get("is_folder"):
                    state["folders"].setdefault(v["target"], {})[v["name"]] = \
                        {"cid": cid, "tu": v.get("tu")}
                else:
                    state["folders"].setdefault(v["target"], {})[v["disp"]] = \
                        {"cid": dest_cid, "tu": v.get("dest_tu")}
                    if v.get("dest") and v.get("meta"):
                        enqueue_backupload(state, v["disp"], dest_cid,
                                           v["dest"], v["meta"])
                del scraped[cid]
            except LimitError:
                raise
            except Exception as e:
                v["attempts"] = v.get("attempts", 0) + 1
                v["next_try"] = now + 600
                log("inbox move retry FAILED (kept, retry in 10min):",
                    v["name"], type(e).__name__, e)
            save_state(state)
        seen_iids = set()
        for item in listdir(INBOX_CID):
            is_folder = str(item.get("fc")) == "0"
            name, tu = item["n"], item.get("tu")
            iid = str(item["cid"]) if is_folder else str(item.get("fid"))
            seen_iids.add(iid)
            if iid in scraped:
                continue  # move pending; handled above / waiting backoff
            p = parked.get(iid)
            if p:
                p.pop("absent_since", None)
            # A rename may move neither stat nor tu; the periodic
            # retry_after re-list is what surfaces it, and a changed
            # name always reprocesses (never skipped as "unchanged").
            renamed = bool(p and p.get("name") and p["name"] != name)
            if renamed:
                log("inbox parked renamed, reprocessing:",
                    p["name"], "->", name)
            if p and not renamed and p.get("tu") == tu \
                    and p.get("count") == stat["count"] \
                    and now < p.get("retry_after", 0):
                continue
            # retry due / changed / renamed: fall through and
            # re-evaluate; every park path below re-arms retry_after,
            # so a still-parked item is re-listed hourly, not every run.
            if not is_folder and os.path.splitext(name)[1].lower() not in VIDEO_EXT:
                continue  # stray non-video file: leave, do not park-spam
            videos = collect_videos(item["cid"]) if is_folder else [item]
            if known_pc is None:
                known_pc = known_pickcodes()
            all_videos = filter_ignored(videos, state, "inbox")
            new_videos = [v for v in all_videos
                          if v.get("pc") not in known_pc]
            # Renamed already-scraped item: pickcodes are all known,
            # but the new name may match/classify now - force a
            # re-scrape over all its videos (dest reused, see below).
            force = renamed and bool(all_videos) and not new_videos
            if not new_videos and not force:
                reason = "无视频文件" if not videos else "已入库/无新视频"
                entry = dict(p or {})
                entry.update(name=name, tu=tu, count=stat["count"])
                if not entry.get("info"):
                    entry["reason"] = reason
                park_inbox(state, iid, entry)
                if not p:
                    log("inbox parked", name, "-", reason, "(留未刮等用户定)")
                save_state(state)
                continue
            if not key:
                # Park with retry_after so adding the key later is
                # picked up even if the inbox count never changes.
                entry = dict(p or {})
                entry.update(name=name, tu=tu, count=stat["count"],
                             reason="TMDB key missing, waiting")
                park_inbox(state, iid, entry, retry_sec=600)
                log("inbox parked (TMDB key missing, retry in 10min) -", name)
                save_state(state)
                continue
            scrape_videos = new_videos or all_videos
            kind_hint = "tv" if (len(scrape_videos) >= 2 or
                                 any(_EP_RE.search(v["n"]) for v in scrape_videos)) else "movie"
            log("inbox candidate", name, "kind", kind_hint,
                "new videos", len(new_videos),
                "(renamed re-scrape)" if force else "")
            try:
                result = scrape_folder(
                    INBOX_NAME, item, scrape_videos, key,
                    kind_hint=kind_hint, bare=not is_folder,
                    dest_override=(p.get("dest") if renamed and p else None))
            except LimitError:
                raise
            except Exception as e:
                # Preserve prior dest/meta/info (renamed re-scrape):
                # the old scrape is still valid local state.
                entry = dict(p or {})
                entry.update(name=name, tu=tu, count=stat["count"])
                if "TMDB no match" in str(e):
                    entry["reason"] = f"TMDB无匹配: {e}"
                    park_inbox(state, iid, entry)
                    log("inbox parked", name, "- TMDB无匹配 (留未刮等用户定)")
                else:
                    entry["reason"] = \
                        f"刮削失败待重试: {type(e).__name__} {e}"
                    park_inbox(state, iid, entry, retry_sec=1800)
                    log("inbox scrape FAILED (retry after 30min):", name,
                        type(e).__name__, e)
                save_state(state)
                continue
            target, why = classify_inbox(result["info"])
            jellyfin_notify(result["dest"])
            if is_folder:
                # Title folder cid is unchanged by a move, so back-upload
                # targets the moved folder either way.
                enqueue_backupload(state, name, iid, result["dest"], result["meta"])
            if target is None:
                # Bare file parked: metadata stays local-only. Never
                # back-upload to the inbox root (it would scatter
                # poster/nfo among unprocessed arrivals, and there is
                # no title folder to hold it yet).
                park_inbox(state, iid,
                           {"name": name, "tu": tu, "count": stat["count"],
                            "reason": why, "info": result["info"],
                            "dest": result["dest"], "disp": result["disp"],
                            "meta": result["meta"]})
                log("inbox parked", name, "-", why, "(已刮入库, 留未刮等用户定分类)")
                save_state(state)
                continue
            # Bare file: create/reuse its 「片名 (年份)」 subfolder in
            # the target category BEFORE moving, so the video and its
            # back-uploaded metadata land inside it - never loose in
            # the category root.
            dest_cid, dest_tu = CATS[target], None
            pending_entry = {"name": name, "target": target, "tu": tu,
                             "is_folder": is_folder, "next_try": now + 600,
                             "attempts": 1, "disp": result["disp"],
                             "dest": result["dest"], "meta": result["meta"]}
            try:
                if not is_folder:
                    dest_cid, dest_tu = ensure_title_folder(
                        target, result["disp"])
                    pending_entry["dest_cid"] = dest_cid
                    pending_entry["dest_tu"] = dest_tu
                move_115(iid, dest_cid)
                landed = any(str(i.get("cid")) == iid or str(i.get("fid")) == iid
                             for i in listdir(dest_cid))
                if not landed:
                    raise RuntimeError("move verify: not in target listing")
            except LimitError:
                scraped[iid] = pending_entry
                save_state(state)
                raise
            except Exception as e:
                scraped[iid] = pending_entry
                log("inbox move FAILED (scraped, kept in inbox, retry in 10min):",
                    name, "->", target, type(e).__name__, e)
                save_state(state)
                continue
            log("inbox moved", name, "->",
                target if is_folder else target + "/" + result["disp"],
                "(", why, ")")
            if is_folder:
                state["folders"].setdefault(target, {})[name] = {"cid": iid, "tu": tu}
            else:
                state["folders"].setdefault(target, {})[result["disp"]] = \
                    {"cid": dest_cid, "tu": dest_tu}
                enqueue_backupload(state, result["disp"], dest_cid,
                                   result["dest"], result["meta"])
            parked.pop(iid, None)
            save_state(state)
        # Parked items absent from this listing were manually
        # classified/deleted. Keep them a day for the main sweep's
        # compensation (pops by cid); after that drop, so a deleted
        # item does not trigger hourly re-lists forever.
        for iid in list(parked):
            if iid in seen_iids or iid in scraped:
                continue
            v = parked[iid]
            v.setdefault("absent_since", now)
            if now - v["absent_since"] >= 24 * 3600:
                log("inbox parked absent >24h, dropping:",
                    v.get("name"), iid)
                del parked[iid]
        save_state(state)
    except LimitError as e:
        state["inbox_backoff_until"] = int(time.time()) + 3600
        save_state(state)
        log("inbox STOP (115 limit/auth, detection backoff 1h):", e)
        return "limit"
    try:
        state["inbox_stat"] = category_stat(INBOX_CID)
    except LimitError as e:
        state["inbox_backoff_until"] = int(time.time()) + 3600
        log("inbox snapshot STOP (115 limit/auth, backoff 1h):", e)
        save_state(state)
        return "limit"
    save_state(state)
    return None

_lock_fd = None
def acquire_lock():
    """Non-blocking flock: timer runs every 2 min but a scrape/
    back-upload run can exceed that; a second instance must skip
    rather than double-scrape/double-upload against shared state.
    The fd stays open for the process lifetime (lock released on
    exit, crash included). Returns False if another instance holds it."""
    global _lock_fd
    if fcntl is None:
        log("WARNING flock unavailable on this platform, no process lock")
        return True
    _lock_fd = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another inc115 instance is running, skipping this run")
        return False
    _lock_fd.seek(0); _lock_fd.truncate()
    _lock_fd.write(str(os.getpid()) + "\n"); _lock_fd.flush()
    return True

def main():
    os.makedirs(BASE, exist_ok=True)
    if not acquire_lock():
        return 0
    state = load_state()
    state.setdefault("inbox_cid", INBOX_CID)
    cats = list(CATS.items())
    probe = state.setdefault("probe", {})
    now = int(time.time())
    # 2-minute inbox check first (1 request when empty/unchanged).
    if inbox_check(state) == "limit":
        return 0  # 115 limiting: no further requests this run
    full = (not state.get("baseline_done")
            or now - state.get("last_full", 0) >= FULL_SWEEP_SEC)
    parent_due = full or now - state.get("last_parent_check", 0) >= PARENT_CHECK_SEC
    if not parent_due:
        # Inbox-only run: only drain back-upload if its backoff has passed
        # (silent, zero requests, while in backoff or nothing pending).
        process_backupload(state, quiet_backoff=True)
        save_state(state)
        return 0
    state["last_parent_check"] = now
    save_state(state)
    stat_at_start = None
    if full:
        check = cats
        stat_at_start = category_stat()
    else:
        stat = category_stat()  # the run's single detection request
        stat_at_start = stat
        if stat == state.get("parent_stat"):
            log("countcheck no change", stat)
            had_pending = bool(state.get("backupload_pending"))
            process_backupload(state)  # no-op unless pending/backoff over
            if had_pending and not state.get("backupload_pending"):
                # Our own back-uploads moved the count; re-snapshot so
                # they do not self-trigger a sweep next run. If pending
                # remains, keep the stale snapshot: next run sees a diff
                # and retries instead of silently absorbing the change.
                state["parent_stat"] = category_stat()
                save_state(state)
                log("countcheck snapshot refreshed after backupload",
                    state["parent_stat"])
            return 0
        log("countcheck changed", state.get("parent_stat"), "->", stat)
        check = cats
    known_pc = known_pickcodes()
    local_folders = media_folders()
    log("run start", "full" if full else "count-changed",
        ",".join(c for c, _ in check),
        "; known strm pickcodes", len(known_pc), "media folders", len(local_folders),
        "tmdb_key", "present" if tmdb_key() else "MISSING",
        "tmdb_proxy", "present" if os.path.exists(TMDB_PROXY_FILE) else "MISSING")
    new_items, changed, compensate = [], [], set()
    # Snapshot each candidate's previous state entry before overwriting it,
    # so a failed/unprocessed candidate can be rolled back and retried next
    # run (popping alone would lose "changed" folders that already exist in
    # the Jellyfin media dir: neither new nor changed on the next run).
    old_prev = {}
    listings = {}
    bare_warned = state.setdefault("bare_warned", {})
    for cat, cid in check:
        items = listdir(cid)
        listings[cat] = items
        prev = state["folders"].setdefault(cat, {})
        # Bare videos saved straight into a category root are never
        # scraped by the main sweep (folders only) - warn once per
        # file instead of silently skipping. They belong
        # in 「未刮」 or a title folder.
        bare_now = set()
        for i in items:
            if str(i.get("fc")) != "0" and \
                    os.path.splitext(i["n"])[1].lower() in VIDEO_EXT:
                bare_now.add(i["n"])
                if bare_warned.get(cat, {}).get(i["n"]) != i.get("tu"):
                    log("WARNING bare video in category root (not scraped,"
                        " move to 未刮 or a title folder):", cat, i["n"])
        bare_warned[cat] = {n: next(i.get("tu") for i in items
                                    if i["n"] == n) for n in bare_now}
        for i in items:
            if str(i.get("fc")) != "0": continue
            name, tu = i["n"], i.get("tu")
            if name not in prev and name not in local_folders:
                new_items.append((cat, i))
                old_prev[(cat, name)] = None
            elif name not in prev and name in local_folders:
                # Local folder exists but classification state was
                # never built (manually classified out of the inbox,
                # or state lost): do NOT skip on directory existence
                # alone. Candidate for compensation - scrape any new
                # videos, else enqueue existing local metadata for
                # back-upload and record the folder in state.
                changed.append((cat, i))
                compensate.add((cat, name))
                old_prev[(cat, name)] = None
                log("compensation candidate (local exists, no state):",
                    cat, name)
            elif name in prev and prev[name].get("tu") != tu:
                changed.append((cat, i))
                old_prev[(cat, name)] = dict(prev[name])
            prev[name] = {"cid": i["cid"], "tu": tu}
        log("cat", cat, "folders", sum(1 for i in items if str(i.get("fc")) == "0"))
    first = not state.get("baseline_done")
    state["baseline_done"] = True
    if full:
        state["last_full"] = now
    save_state(state)
    if first:
        for cat, _ in check:
            probe[cat] = snapshot_from_listing(listings[cat])
        try:
            state["parent_stat"] = category_stat()
        except LimitError as e:
            log("countcheck baseline snapshot STOP (115 limit/auth):", e)
        save_state(state)
        # Compensation candidates are not absorbed by the baseline:
        # roll their state back so the next sweep compensates them
        # (back-upload enqueue) instead of marking them processed.
        for cat, name in compensate:
            state["folders"].get(cat, {}).pop(name, None)
        if compensate:
            log("baseline: compensation deferred to next sweep:",
                len(compensate))
            save_state(state)
        log("baseline established; treating existing folders as processed, new:", len(new_items))
        # On first run, folders already in Jellyfin are not new; anything else is reported, not scraped.
        for cat, i in new_items: log("BASELINE-UNMATCHED (report only)", cat, i["n"])
        log("run done (baseline)")
        return 0
    targets = new_items + changed
    key = tmdb_key()
    failures = state.setdefault("failures", {})
    retry_cats = set()  # cats with a rolled-back candidate: keep probe stale

    def rollback(cat, i):
        old = old_prev.get((cat, i["n"]))
        if old is None:
            state["folders"][cat].pop(i["n"], None)
        else:
            state["folders"][cat][i["n"]] = old

    parked_by_cid = state.get("inbox_parked") or {}
    for idx, (cat, i) in enumerate(targets):
        log("candidate", cat, i["n"])
        fkey = f"{cat}/{i['n']}/{i.get('tu')}"
        try:
            videos = filter_ignored(
                [v for v in collect_videos(i["cid"]) if v.get("pc") not in known_pc],
                state, f"{cat}/{i['n']}")
            log("  new videos", len(videos))
            if not videos:
                # Compensation: already ingested (all pickcodes known)
                # but classification/back-upload state may never have
                # been built (manual classification). Enqueue the
                # local metadata idempotently (done-sha/pending are
                # skipped; landed copies reconcile without re-upload)
                # and clear any parked entry for this cid. State
                # prev[] was already recorded above.
                p_entry = parked_by_cid.get(str(i["cid"])) or {}
                dest = p_entry.get("dest") or local_dest_for(cat, i["n"])
                meta = local_meta_names(dest) if dest else []
                if dest and meta:
                    queued = enqueue_backupload(
                        state, i["n"], i["cid"], dest, meta)
                    log("  compensation backupload queued", queued,
                        "of", len(meta), "local metadata for", cat, i["n"])
                elif (cat, i["n"]) in compensate:
                    log("  WARNING compensation: no local metadata found",
                        "for", cat, i["n"], "dest", dest)
                if str(i["cid"]) in parked_by_cid:
                    del parked_by_cid[str(i["cid"])]
                    log("  compensation cleared parked entry", i["n"])
                    save_state(state)
                failures.pop(fkey, None)
                continue
            if not key:
                log("  SKIP scrape: TMDB key missing at", TMDB_KEY_FILE, "- item left for later run")
                # roll back so it is retried once key arrives
                rollback(cat, i)
                retry_cats.add(cat)
                save_state(state)
                continue
            result = scrape_folder(cat, i, videos, key)
            jellyfin_notify(result["dest"])
            enqueue_backupload(state, i["n"], i["cid"],
                               result["dest"], result["meta"])
            if str(i["cid"]) in parked_by_cid:
                del parked_by_cid[str(i["cid"])]
                log("  cleared parked entry after scrape", i["n"])
                save_state(state)
            failures.pop(fkey, None)
        except LimitError:
            # 115 limit/auth: stop the whole run, but roll back this and all
            # unprocessed candidates so none is silently dropped. Probe
            # snapshots stay stale so changed cats are rechecked next run.
            for cat2, i2 in targets[idx:]:
                rollback(cat2, i2)
            save_state(state)
            raise
        except Exception as e:
            # One bad candidate (e.g. TMDB no match) must not kill the run
            # or lose the candidates after it. Retry it on later runs, but
            # park it after 12 failures until the folder changes again, so
            # a permanently unmatchable legacy folder does not error every
            # run forever.
            n = failures.get(fkey, 0) + 1
            failures[fkey] = n
            if n < 12:
                log("  ERROR candidate (attempt", n, "of 12, will retry):",
                    type(e).__name__, e)
                rollback(cat, i)
                retry_cats.add(cat)
            else:
                log("  ERROR candidate (attempt", n, "- parked until folder changes):",
                    type(e).__name__, e)
            save_state(state)
            continue
    # Refresh probe snapshots only for cats fully processed (fallback
    # data; detection is count-based now).
    for cat, _ in check:
        if cat not in retry_cats:
            probe[cat] = snapshot_from_listing(listings[cat])
    save_state(state)
    process_backupload(state)
    if not state.get("backupload_pending"):
        # Back-upload fully done: re-read counts and snapshot them, so
        # our own uploaded metadata does not self-trigger. Rolled-back
        # candidates do NOT block the snapshot: updating it cannot hide
        # new items (any later add moves the count again), it only
        # defers that candidate's retry to the next count change or the
        # 6h sweep - far cheaper than full-listing 9 categories every
        # 10 min while a candidate keeps failing. Pending uploads DO
        # block it, per design: keep the stale snapshot until they land.
        try:
            state["parent_stat"] = category_stat()
            save_state(state)
            log("countcheck snapshot", state["parent_stat"],
                "retry deferred:", ",".join(sorted(retry_cats)) or "-")
        except LimitError as e:
            log("countcheck snapshot refresh STOP (115 limit/auth):", e)
    else:
        # Pending uploads remain: snapshot the PRE-upload counts, not
        # current ones. Anything landing after this point (our uploads
        # or a user add) moves the count and re-triggers detection, so
        # nothing is absorbed unseen; if nothing lands (backoff), the
        # next run is a cheap 1-request no-change that retries pending.
        if stat_at_start is not None:
            state["parent_stat"] = stat_at_start
            save_state(state)
        log("countcheck snapshot = pre-upload counts (pending",
            len(state.get("backupload_pending") or []), ")",
            state.get("parent_stat"))
    log("run done")
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except LimitError as e:
        log("STOP (115 limit/auth):", e)
        sys.exit(2)
    except Exception as e:
        log("ERROR:", type(e).__name__, e)
        sys.exit(1)
