#!/usr/bin/env python3
"""Read-only 115 full inventory + STRM reconciliation. Never fixes anything."""
import json, os, re, sys, time, urllib.request, urllib.parse, urllib.error
from collections import Counter, defaultdict

CATS = {
    "国语电视剧": "REPLACE_WITH_YOUR_CID", "国语电影": "REPLACE_WITH_YOUR_CID",
    "电视剧": "REPLACE_WITH_YOUR_CID", "电影": "REPLACE_WITH_YOUR_CID",
    "动漫": "REPLACE_WITH_YOUR_CID", "纪录片": "REPLACE_WITH_YOUR_CID",
    "TVB 剧集": "REPLACE_WITH_YOUR_CID", "综艺": "REPLACE_WITH_YOUR_CID",
    "台剧": "REPLACE_WITH_YOUR_CID", "未刮": "REPLACE_WITH_YOUR_CID",
}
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

def api(params):
    global REQ
    p = {"aid": 1, "o": "user_ptime", "asc": 0, "format": "json"}
    p.update(params)
    u = "https://webapi.115.com/files?" + urllib.parse.urlencode(p)
    r = urllib.request.Request(u, headers={"Cookie": cookie(), "User-Agent": UA, "Referer": "https://115.com/"})
    REQ += 1
    try:
        with _opener.open(r, timeout=60) as x:
            body = x.read()
    except urllib.error.HTTPError as e:
        print(f"ABORT HTTP {e.code} params={ {k:v for k,v in params.items()} }"); sys.exit(2)
    try:
        b = json.loads(body)
    except Exception:
        print("ABORT non-JSON response, first 200 bytes:", body[:200]); sys.exit(2)
    if not b.get("state"):
        print("ABORT state=false", b.get("error") or b.get("msg") or b); sys.exit(2)
    return b

def pilot():
    # one small page on 电影: type=4 (video) + show_dir + stdir (recursive?)
    b = api({"cid": CATS["电影"], "type": 4, "show_dir": 1, "limit": 10, "offset": 0})
    print("count field:", b.get("count"), "data len:", len(b.get("data") or []))
    for i in (b.get("data") or [])[:10]:
        print({k: i.get(k) for k in ("n", "fid", "cid", "pid", "pc", "s", "sha", "ico", "fco") if k in i},
              "keys:", sorted(i.keys()))
    print("requests:", REQ)

def fetch_all():
    items, per_cat = [], {}
    for name, cid in CATS.items():
        off, got, total = 0, [], None
        while True:
            b = api({"cid": cid, "type": 4, "show_dir": 1, "limit": 1150, "offset": off})
            cnt = b.get("count")
            d = b.get("data") or []
            if total is None: total = cnt
            elif cnt != total:
                print(f"ABORT count changed {name} {total}->{cnt}"); sys.exit(2)
            if not d and off < (total or 0):
                print(f"ABORT empty page {name} off={off} total={total}"); sys.exit(2)
            got += d
            print(name, "page off", off, "got", len(d), "count", cnt, flush=True)
            if len(got) >= (total or 0) or len(d) < 1150: break
            off += len(d); time.sleep(4)
        per_cat[name] = {"cid": cid, "count_field": total, "fetched": len(got)}
        for i in got:
            i["_cat"] = name
        items += got
        time.sleep(4)
    return items, per_cat

def main():
    if len(sys.argv) > 1 and sys.argv[1] == "pilot":
        pilot(); return
    if len(sys.argv) > 1 and sys.argv[1] == "reconcile":
        saved = json.load(open("/opt/inc115/inventory-20261222.json"))
        inv = saved["videos"]; REQ_LOCAL = saved["requests"]
        globals()["REQ"] = REQ_LOCAL
        reconcile(inv); return
    scanned = time.strftime("%F %T")
    raw, per_cat = fetch_all()
    folders = [i for i in raw if not i.get("fid")]
    videos = [i for i in raw if i.get("fid")]
    inv = [{"fid": str(i["fid"]), "parent_cid": str(i.get("pid") or ""), "name": i.get("n"),
            "size": i.get("s"), "sha1": (i.get("sha") or "").upper(), "pickcode": i.get("pc"),
            "category": i["_cat"], "scanned_at": scanned} for i in videos]
    out = {"scanned_at": scanned, "requests": REQ, "per_category": per_cat,
           "folder_rows_returned": len(folders), "video_count": len(inv), "videos": inv}
    with open("/opt/inc115/inventory-20261222.json", "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("saved inventory videos", len(inv), "folder rows", len(folders), "requests", REQ)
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
    with open("/opt/inc115/inventory-20261222-reconcile.json", "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in rep.items() if not k.endswith("_detail")}, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    main()
