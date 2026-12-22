#!/usr/bin/env python3
"""115 full inventory + STRM reconciliation. Read-only toward 115 and
the media tree (writes only its inventory/reconcile JSON). Never fixes.

Traversal is explicitly recursive: every category folder and every
subfolder under it is listed page by page (the old version listed only
the category root with a type=4 video filter and silently relied on
that filter recursing into title subfolders, which is undocumented).
Folders are rows with fc == "0" (their cid is the folder id); videos
are file rows whose extension is in VIDEO_EXT (same list as inc115.py,
keep the two in sync). Request count is therefore about one request
per directory plus extra pages for large directories, serial with a
1s gap between requests (same pacing as inc115) -- run it manually
and infrequently, not on a timer.

Pagination completeness is verified per directory: the count field
must be present, stable across pages, and exactly matched by the
number of rows fetched, with no duplicate row in a directory and no
duplicate video fid anywhere. Anything that would make the inventory
silently incomplete (count mismatch, empty page before count is
reached, malformed folder/file row, nesting deeper than MAX_DEPTH)
aborts with exit 2 BEFORE anything is written, so a previous good
inventory.json is never overwritten by a partial one. Content
oddities that do not compromise completeness (empty folders, folders
whose subtree has no video, bare videos in a category root, nesting
deeper than category/title/season, a folder cid seen twice) are
counted and listed under "anomalies" in the inventory JSON and in
per_category, and printed as a summary; they do not abort.
"""
INV = "/opt/inc115/inventory.json"
REC = "/opt/inc115/inventory-reconcile.json"
import json, os, re, sys, time, urllib.request, urllib.parse, urllib.error
from collections import Counter, defaultdict

CATS = {
    "国语电视剧": "REPLACE_WITH_YOUR_CID", "国语电影": "REPLACE_WITH_YOUR_CID",
    "电视剧": "REPLACE_WITH_YOUR_CID", "电影": "REPLACE_WITH_YOUR_CID",
    "动漫": "REPLACE_WITH_YOUR_CID", "纪录片": "REPLACE_WITH_YOUR_CID",
    "TVB 剧集": "REPLACE_WITH_YOUR_CID", "综艺": "REPLACE_WITH_YOUR_CID",
    "台剧": "REPLACE_WITH_YOUR_CID", "未刮": "REPLACE_WITH_YOUR_CID",
}
# Same extension list inc115.py uses to recognise videos; keep in sync.
VIDEO_EXT = {".mkv", ".mp4", ".iso", ".avi", ".mov", ".wmv", ".ts",
             ".m2ts", ".rmvb", ".flv", ".webm"}
PAGE_LIMIT = 500     # rows per listing page (inc115 listdir uses 500)
MAX_DEPTH = 8        # category root is depth 0; abort beyond this
MAX_DIRS = 10000     # safety cap on directories visited per run
REQ_SLEEP = 1.0      # serial pacing between 115 requests, as inc115
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
REQ = 0
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ck = None
def cookie():
    global _ck
    if _ck is None:
        c = json.load(open("/opt/inc115/cookie.json"))["cookie"]
        _ck = "; ".join(f"{k}={v}" for k, v in c.items()) if isinstance(c, dict) else c
    return _ck

def write_json_0600(path, obj):
    """Atomic JSON write with 0600 (inventory/reconcile list pickcodes
    and library paths; private by default)."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise
    os.replace(tmp, path)
    os.chmod(path, 0o600)

def abort(msg):
    print("ABORT", msg, "- no inventory written"); sys.exit(2)

def api(params):
    global REQ
    if REQ:
        time.sleep(REQ_SLEEP)
    p = {"aid": 1, "o": "user_ptime", "asc": 0, "format": "json"}
    p.update(params)
    u = "https://webapi.115.com/files?" + urllib.parse.urlencode(p)
    r = urllib.request.Request(u, headers={"Cookie": cookie(), "User-Agent": UA, "Referer": "https://115.com/"})
    REQ += 1
    try:
        with _opener.open(r, timeout=60) as x:
            body = x.read()
    except urllib.error.HTTPError as e:
        abort(f"HTTP {e.code} params={ {k:v for k,v in params.items()} }")
    try:
        b = json.loads(body)
    except Exception:
        abort(f"non-JSON response, first 200 bytes: {body[:200]!r}")
    if not b.get("state"):
        abort(f"state=false {b.get('error') or b.get('msg') or b}")
    return b

def pilot():
    # one small page on the 电影 category root only (no recursion):
    # shows how folder rows (fc=0) and file rows look in a raw listing
    b = api({"cid": CATS["电影"], "show_dir": 1, "limit": 10, "offset": 0})
    print("count field:", b.get("count"), "data len:", len(b.get("data") or []))
    for i in (b.get("data") or [])[:10]:
        print({k: i.get(k) for k in ("n", "fid", "cid", "pid", "pc", "s", "sha", "fc") if k in i},
              "keys:", sorted(i.keys()))
    print("requests:", REQ)

def list_dir(cid, label):
    """All rows of one directory, paginated, completeness-checked.

    Returns (rows, count_field). Aborts (exit 2, nothing written) if
    the count field is missing/invalid, changes between pages, a page
    is empty or oversized before count rows are fetched, a row repeats
    within the directory, or the fetched total != count."""
    rows, seen, total, off = [], set(), None, 0
    while total is None or len(rows) < total:
        b = api({"cid": cid, "show_dir": 1, "limit": PAGE_LIMIT, "offset": off})
        try:
            cnt = int(b.get("count"))
        except (TypeError, ValueError):
            abort(f"missing/invalid count field {label} cid={cid} count={b.get('count')!r}")
        if cnt < 0:
            abort(f"negative count {label} cid={cid} count={cnt}")
        if total is None:
            total = cnt
        elif cnt != total:
            abort(f"count changed {label} cid={cid} {total}->{cnt}")
        d = b.get("data")
        if not isinstance(d, list):
            abort(f"data is not a list {label} cid={cid}")
        if len(d) > PAGE_LIMIT:
            abort(f"oversized page {label} cid={cid} page={len(d)} limit={PAGE_LIMIT}")
        if not d and len(rows) < total:
            abort(f"empty page {label} cid={cid} off={off} fetched={len(rows)} total={total}")
        for i in d:
            key = ("fid", str(i.get("fid"))) if i.get("fid") else \
                  ("cid", str(i.get("cid"))) if i.get("cid") else None
            if key is not None:
                if key in seen:
                    abort(f"duplicate row in one directory {label} cid={cid} {key} "
                          f"(pagination overlap?)")
                seen.add(key)
        rows += d
        if len(rows) > total:
            abort(f"fetched more than count {label} cid={cid} fetched={len(rows)} total={total}")
        print(label, "page off", off, "got", len(d), "count", total, flush=True)
        off += len(d)
    if len(rows) != total:
        abort(f"incomplete {label} cid={cid} fetched={len(rows)} total={total}")
    return rows, total

def fetch_all():
    """Recursively list every category. Returns (video_rows, per_cat,
    anomalies, folder_rows_total). Each video row gains _cat, _path
    (category/title/.../name) and _dir_cid (containing folder)."""
    videos, per_cat = [], {}
    anomalies = {"empty_dirs": [], "dirs_without_videos": [],
                 "bare_videos_in_category_root": [], "deep_dirs": [],
                 "duplicate_dirs": [], "empty_category_roots": [],
                 "videos_missing_pickcode": [], "rows_missing_name": []}
    visited = {}        # folder cid -> first path seen (cycle/dup guard)
    seen_fid = {}       # video fid -> path (duplicate = overlap, abort)
    folder_rows_total = 0
    for name, cid in CATS.items():
        cat_videos, dir_records = [], []
        non_video_ext = Counter()
        fetched_rows = folder_rows = 0
        root_count = root_fetched = None
        stack = [(str(cid), name, 0)]   # (cid, path, depth), DFS
        while stack:
            dcid, path, depth = stack.pop()
            if dcid in visited:
                anomalies["duplicate_dirs"].append(
                    {"cid": dcid, "first_path": visited[dcid], "again_path": path})
                print("ANOMALY duplicate dir skipped", path, "first seen at",
                      visited[dcid], flush=True)
                continue
            if len(visited) >= MAX_DIRS:
                abort(f"more than {MAX_DIRS} directories (runaway recursion?) at {path}")
            visited[dcid] = path
            rows, cnt = list_dir(dcid, path)
            if depth == 0:
                root_count, root_fetched = cnt, len(rows)
                if cnt == 0:
                    anomalies["empty_category_roots"].append(path)
            fetched_rows += len(rows)
            rec = {"path": path, "cid": dcid, "depth": depth,
                   "entries": len(rows), "direct_videos": 0}
            dir_records.append(rec)
            if depth >= 3:
                anomalies["deep_dirs"].append(path)
            subdirs = []
            for i in rows:
                iname = i.get("n")
                if not iname:
                    anomalies["rows_missing_name"].append(
                        {"dir": path, "fid": i.get("fid"), "cid": i.get("cid")})
                    iname = str(i.get("fid") or i.get("cid") or "?")
                ipath = path + "/" + iname
                if str(i.get("fc")) == "0":
                    folder_rows += 1
                    if not i.get("cid"):
                        abort(f"folder row without cid at {ipath}")
                    if depth + 1 > MAX_DEPTH:
                        abort(f"nesting deeper than MAX_DEPTH={MAX_DEPTH} at {ipath} "
                              f"(inventory would be incomplete)")
                    subdirs.append((str(i["cid"]), ipath, depth + 1))
                else:
                    if not i.get("fid"):
                        abort(f"file row without fid at {ipath}")
                    ext = os.path.splitext(iname)[1].lower()
                    if ext in VIDEO_EXT:
                        fid = str(i["fid"])
                        if fid in seen_fid:
                            abort(f"duplicate video fid {fid} at {ipath} and "
                                  f"{seen_fid[fid]} (pagination/recursion overlap?)")
                        seen_fid[fid] = ipath
                        i["_cat"], i["_path"], i["_dir_cid"] = name, ipath, dcid
                        cat_videos.append(i)
                        rec["direct_videos"] += 1
                        if depth == 0:
                            anomalies["bare_videos_in_category_root"].append(ipath)
                        if not i.get("pc"):
                            anomalies["videos_missing_pickcode"].append(ipath)
                    else:
                        non_video_ext[ext or "(no ext)"] += 1
            stack.extend(reversed(subdirs))
        # subtree video counts for the anomaly stats (dirs are few,
        # videos a few thousand: a prefix scan is plenty)
        empty_dirs, no_video_dirs = [], []
        for rec in dir_records:
            if rec["depth"] == 0:
                continue    # category roots: see empty_category_roots
            if rec["entries"] == 0:
                empty_dirs.append(rec["path"])
            prefix = rec["path"] + "/"
            if not any(v["_path"].startswith(prefix) for v in cat_videos):
                no_video_dirs.append(rec["path"])
        anomalies["empty_dirs"] += empty_dirs
        anomalies["dirs_without_videos"] += no_video_dirs
        folder_rows_total += folder_rows
        per_cat[name] = {
            "cid": cid,
            # count_field/root_fetched: the category root listing alone
            # (old versions reported only this); fetched: every row
            # fetched recursively under the category.
            "count_field": root_count, "root_fetched": root_fetched,
            "fetched": fetched_rows,
            "dirs_visited": len(dir_records), "folder_rows": folder_rows,
            "videos": len(cat_videos),
            "non_video_files": sum(non_video_ext.values()),
            "non_video_ext_counts": dict(non_video_ext),
            "empty_dirs": empty_dirs,
            "dirs_without_videos": no_video_dirs,
            "bare_videos_in_root": [p for p in
                                    anomalies["bare_videos_in_category_root"]
                                    if p.startswith(name + "/")],
        }
        videos += cat_videos
        print(name, "done: dirs", len(dir_records), "videos", len(cat_videos),
              "non-video files", sum(non_video_ext.values()),
              "empty dirs", len(empty_dirs),
              "dirs without videos", len(no_video_dirs), flush=True)
    return videos, per_cat, anomalies, folder_rows_total

def main():
    if len(sys.argv) > 1 and sys.argv[1] == "pilot":
        pilot(); return
    if len(sys.argv) > 1 and sys.argv[1] == "reconcile":
        saved = json.load(open(INV))
        inv = saved["videos"]; REQ_LOCAL = saved["requests"]
        globals()["REQ"] = REQ_LOCAL
        reconcile(inv); return
    scanned = time.strftime("%F %T")
    raw, per_cat, anomalies, folder_rows = fetch_all()
    inv = [{"fid": str(i["fid"]),
            "parent_cid": str(i.get("pid") or i["_dir_cid"]),
            "name": i.get("n"), "path": i["_path"],
            "size": i.get("s"), "sha1": (i.get("sha") or "").upper(),
            "pickcode": i.get("pc"),
            "category": i["_cat"], "scanned_at": scanned} for i in raw]
    out = {"scanned_at": scanned, "requests": REQ, "per_category": per_cat,
           "traversal": {"recursive": True, "page_limit": PAGE_LIMIT,
                         "max_depth": MAX_DEPTH},
           "folder_rows_returned": folder_rows, "video_count": len(inv),
           "anomalies": anomalies,
           "anomaly_counts": {k: len(v) for k, v in anomalies.items()},
           "videos": inv}
    write_json_0600(INV, out)
    print("saved inventory videos", len(inv), "folder rows", folder_rows,
          "requests", REQ)
    print("anomaly counts", json.dumps(out["anomaly_counts"], ensure_ascii=False))
    reconcile(inv)

def reconcile(inv):
    strms = []
    for root in ("/opt/jellyfin/media/movies", "/opt/jellyfin/media/tvshows"):
        for dp, _, files in os.walk(root):
            for fn in files:
                if fn.endswith(".strm"):
                    txt = open(os.path.join(dp, fn)).read()
                    m = re.search(r"/play115/([0-9a-z]+)/(\d+)/([0-9A-Fa-f]{40})/(\d+)/", txt)
                    title = os.path.relpath(dp, root).split(os.sep)[0]
                    strms.append({"path": os.path.join(dp, fn), "pc": m.group(1) if m else None,
                                  "fid": m.group(2) if m else None,
                                  "sha1": m.group(3).upper() if m else None,
                                  "size": int(m.group(4)) if m else None, "title": title})
    by_pc = defaultdict(list); by_fid = defaultdict(list); by_sha = defaultdict(list)
    for v in inv:
        by_pc[v["pickcode"]].append(v); by_fid[v["fid"]].append(v)
        if v["sha1"]: by_sha[v["sha1"]].append(v)
    strm_pc = Counter(s["pc"] for s in strms if s["pc"])
    strm_fids = {s["fid"] for s in strms if s["fid"]}
    match, changed, orphan, sha_only = [], [], [], []
    for s in strms:
        if s["pc"] and s["pc"] in by_pc: match.append(s)
        elif s["fid"] and s["fid"] in by_fid:
            v = by_fid[s["fid"]][0]
            changed.append({**s, "new_pc": v["pickcode"], "cat": v["category"], "vname": v["name"]})
        elif s["sha1"] and s["sha1"] in by_sha:
            v = by_sha[s["sha1"]][0]
            sha_only.append({**s, "new_pc": v["pickcode"], "new_fid": v["fid"], "cat": v["category"], "vname": v["name"]})
        else: orphan.append(s)
    inv_no_strm = [v for v in inv if v["pickcode"] not in strm_pc and v["fid"] not in strm_fids]
    rep = {"strm_total": len(strms), "strm_unparsed": sum(1 for s in strms if not s["pc"]),
           "match": len(match), "pickcode_changed_same_fid": len(changed),
           "sha_match_fid_changed": len(sha_only), "strm_orphan_no_115": len(orphan),
           "inv_no_strm": len(inv_no_strm),
           "dup_strm_pickcode": {pc: n for pc, n in strm_pc.items() if n > 1},
           "dup_fid_in_115": {f: len(v) for f, v in by_fid.items() if len(v) > 1},
           "dup_sha_in_115_count": sum(1 for v in by_sha.values() if len(v) > 1),
           "ext_counts": dict(Counter(os.path.splitext(v["name"] or "")[1].lower() for v in inv)),
           "changed_by_title": dict(Counter(c["title"] for c in changed)),
           "sha_only_by_title": dict(Counter(c["title"] for c in sha_only)),
           "orphan_by_title": dict(Counter(s["title"] for s in orphan)),
           "inv_no_strm_by_cat": dict(Counter(v["category"] for v in inv_no_strm)),
           "inv_no_strm_names": [v["category"] + "/" + (v["name"] or "") for v in inv_no_strm],
           "changed_detail": changed, "sha_only_detail": sha_only, "orphan_detail": orphan}
    write_json_0600(REC, rep)
    print(json.dumps({k: v for k, v in rep.items() if not k.endswith("_detail")}, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    main()
