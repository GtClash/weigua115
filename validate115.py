#!/usr/bin/env python3
"""Read-only acceptance validator for the 115 + Jellyfin library (MVP).

Never writes to the media tree, never triggers scans, never talks to 115.
Inputs: inventory json (from inventory115.py), local media dir, Jellyfin API
(temp ApiKey inserted into DB, deleted afterwards, verified 0), inc115 state.
Output: summary + detail JSON; diff vs previous report; exit 1 on FAIL or
new problems vs previous run, else 0.
"""
import argparse, json, os, re, sqlite3, sys, time, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

# Known exceptions: reported as WHITELIST/WARN, never FAIL.
WHITELIST = {
    "no_genre_titles": ["", "", ""],  # 例外清单按你库实际情况填
    "tmdb_no_match": [""],                            # inc115 failure candidate, known
    "person_no_avatar_known": 0,  # 按你库的实际情况填
}
EP_PAT = re.compile(r"S\d{1,2}E\d{1,3}|(?<![A-Za-z0-9])E\d{1,3}(?![0-9])", re.I)
PC_PAT = re.compile(r"/play115/([A-Za-z0-9]+)/")

def load_inventory(path):
    inv = json.load(open(path))
    return inv, inv.get("videos", [])

def scan_strm(media):
    out = []
    for dp, dn, fn in os.walk(media):
        dn.sort()
        for f in sorted(fn):
            if f.endswith(".strm"):
                p = os.path.join(dp, f)
                try:
                    txt = open(p, encoding="utf-8", errors="replace").read()
                except OSError:
                    txt = ""
                m = PC_PAT.search(txt)
                out.append({"path": p, "pickcode": m.group(1) if m else None})
    return out

def parse_nfo(path):
    try:
        root = ET.parse(path).getroot()
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}
    def txt(tag):
        el = root.find(tag)
        return el.text.strip() if el is not None and el.text else ""
    tmdb = txt("tmdbid")
    if not tmdb:
        for el in root.findall("uniqueid"):
            if el.get("type") == "tmdb" and el.text:
                tmdb = el.text.strip()
    return {"ok": True, "title": txt("title"), "tmdbid": tmdb,
            "genres": [g.text.strip() for g in root.findall("genre") if g.text],
            "actors": len(root.findall("actor"))}

def jf_items(base, db_path):
    """Temp ApiKey via DB insert -> GET items -> delete key -> verify 0."""
    token = "validate115-" + str(int(time.time()))
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    con = sqlite3.connect(db_path)
    con.execute("INSERT INTO ApiKeys (DateCreated, DateLastActivity, Name, AccessToken) VALUES (?,?,?,?)",
                (now, now, "validate115-temp", token))
    con.commit(); con.close()
    try:
        q = urllib.parse.urlencode({
            "Recursive": "true", "IncludeItemTypes": "Movie,Episode",
            "Fields": "Path,MediaStreams,Genres,ProviderIds", "Limit": "10000"})
        req = urllib.request.Request(base + "/Items?" + q,
                                     headers={"Authorization": f'MediaBrowser Token="{token}"'})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.load(r)
        return data.get("Items", [])
    finally:
        con = sqlite3.connect(db_path)
        con.execute("DELETE FROM ApiKeys WHERE AccessToken=?", (token,))
        con.commit()
        left = con.execute("SELECT COUNT(*) FROM ApiKeys").fetchone()[0]
        con.close()
        if left != 0:
            print(f"WARN ApiKeys left={left}", file=sys.stderr)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inventory", default="/opt/inc115/inventory.json")
    ap.add_argument("--media", default="/opt/jellyfin/media")
    ap.add_argument("--state", default="/opt/inc115/state.json")
    ap.add_argument("--jf", default="http://127.0.0.1:8096")
    ap.add_argument("--jf-db", default="/opt/jellyfin/config/data/jellyfin.db")
    ap.add_argument("--container-media", default="/media")
    ap.add_argument("--out", default="")
    ap.add_argument("--prev", default="")
    ap.add_argument("--no-jf", action="store_true")
    a = ap.parse_args()

    problems = []   # FAIL
    warnings = []   # WARN / whitelist
    def fail(kind, detail): problems.append({"kind": kind, "detail": detail})
    def warn(kind, detail): warnings.append({"kind": kind, "detail": detail})

    inv, videos = load_inventory(a.inventory)
    # 1) inventory integrity
    fids = Counter(v["fid"] for v in videos)
    dup_fid = [f for f, c in fids.items() if c > 1]
    if dup_fid: fail("inventory_dup_fid", dup_fid[:20])
    if inv.get("video_count") not in (None, len(videos)):
        fail("inventory_count_mismatch", {"declared": inv.get("video_count"), "actual": len(videos)})
    inv_pc = {v["pickcode"]: v for v in videos}

    # 2) STRM <-> inventory
    strms = scan_strm(a.media)
    strm_pc = Counter(s["pickcode"] for s in strms if s["pickcode"])
    unparsed = [s["path"] for s in strms if not s["pickcode"]]
    if unparsed: fail("strm_unparsed", unparsed[:20])
    dup_pc = {p: c for p, c in strm_pc.items() if c > 1}
    if dup_pc: fail("strm_dup_pickcode", dup_pc)
    dead = [s["path"] for s in strms if s["pickcode"] and s["pickcode"] not in inv_pc]
    if dead: fail("strm_dead_pickcode", dead[:50])
    # User-ignored pickcodes (inc115 state): deliberately not in the
    # library (e.g. deleted duplicate version) -> whitelist, not FAIL.
    try:
        ignored_pc = set(json.load(open(a.state)).get("ignored_pickcodes") or {})
    except Exception:
        ignored_pc = set()
    missing_strm = [v["name"] for v in videos
                    if v["pickcode"] not in strm_pc and v["pickcode"] not in ignored_pc]
    ignored_no_strm = [v["name"] for v in videos
                       if v["pickcode"] not in strm_pc and v["pickcode"] in ignored_pc]
    if missing_strm: fail("inventory_no_strm", missing_strm[:50])
    if ignored_no_strm: warn("whitelist_ignored_pickcodes_no_strm", ignored_no_strm[:50])

    # 3) per-STRM local metadata
    ep_thumb_missing, ep_parse_fail, nfo_missing, nfo_bad = [], [], [], []
    poster_missing, fanart_missing = [], []
    for s in strms:
        p, base, d = s["path"], s["path"][:-5], os.path.dirname(s["path"])
        is_tv = os.sep + "tvshows" + os.sep in p
        if not os.path.exists(base + ".nfo"):
            nfo_missing.append(p)
        if is_tv:
            if not os.path.exists(base + "-thumb.jpg"):
                ep_thumb_missing.append(p)
            if not EP_PAT.search(os.path.basename(p)):
                ep_parse_fail.append(p)
        else:
            if not (os.path.exists(os.path.join(d, "poster.jpg")) or os.path.exists(base + "-poster.jpg")):
                poster_missing.append(p)
            if not (os.path.exists(os.path.join(d, "fanart.jpg")) or os.path.exists(base + "-fanart.jpg")):
                fanart_missing.append(p)
    if nfo_missing: fail("episode_movie_nfo_missing", nfo_missing[:50])
    if ep_thumb_missing: fail("episode_thumb_missing", ep_thumb_missing[:50])
    if ep_parse_fail: warn("episode_number_parse_fail", ep_parse_fail[:20])
    if poster_missing: fail("poster_missing", poster_missing[:50])
    if fanart_missing: fail("fanart_missing", fanart_missing[:50])

    # 4) title-level NFO + images
    title_stats = {"movies": 0, "series": 0, "no_genre": [], "no_tmdbid": [],
                   "no_title": [], "nfo_unparseable": [], "no_clearlogo": [],
                   "no_actors": [], "season_poster_missing": []}
    def check_title(d, nfo_name, kind):
        title_stats[kind] += 1
        nfo = os.path.join(d, nfo_name)
        if kind == "movies":
            # collection folders: check each strm-base nfo instead
            bases = [f[:-5] for f in os.listdir(d) if f.endswith(".strm")]
            targets = [os.path.join(d, b + ".nfo") for b in bases] or ([nfo] if os.path.exists(nfo) else [])
        else:
            targets = [nfo] if os.path.exists(nfo) else []
            if not targets:
                fail("tvshow_nfo_missing", d); return
        for t in targets:
            r = parse_nfo(t)
            if not r["ok"]:
                title_stats["nfo_unparseable"].append(t); continue
            if not r["title"]: title_stats["no_title"].append(t)
            if not r["tmdbid"]: title_stats["no_tmdbid"].append(t)
            if not r["genres"]: title_stats["no_genre"].append(t)
            if r["actors"] == 0: title_stats["no_actors"].append(t)
        if not os.path.exists(os.path.join(d, "clearlogo.png")):
            # per-movie clearlogo in collection folders counts as present
            if not any(f.endswith("-clearlogo.png") for f in os.listdir(d)):
                title_stats["no_clearlogo"].append(d)
    movies_dir, tv_dir = os.path.join(a.media, "movies"), os.path.join(a.media, "tvshows")
    if os.path.isdir(movies_dir):
        for name in sorted(os.listdir(movies_dir)):
            d = os.path.join(movies_dir, name)
            if os.path.isdir(d):
                # nested collection (e.g. 阿凡达.1-3部全/subdirs): descend one level if no strm here
                if any(f.endswith(".strm") for f in os.listdir(d)):
                    check_title(d, "movie.nfo", "movies")
                else:
                    for sub in sorted(os.listdir(d)):
                        sd = os.path.join(d, sub)
                        if os.path.isdir(sd):
                            check_title(sd, "movie.nfo", "movies")
    if os.path.isdir(tv_dir):
        for name in sorted(os.listdir(tv_dir)):
            d = os.path.join(tv_dir, name)
            if not os.path.isdir(d): continue
            check_title(d, "tvshow.nfo", "series")
            if not os.path.exists(os.path.join(d, "poster.jpg")):
                fail("series_poster_missing", d)
            if not os.path.exists(os.path.join(d, "fanart.jpg")):
                fail("series_fanart_missing", d)
            for sub in sorted(os.listdir(d)):
                m = re.match(r"Season (\d+)$", sub)
                if m and os.path.isdir(os.path.join(d, sub)):
                    n = int(m.group(1))
                    if not any(os.path.exists(os.path.join(d, c)) for c in
                               (f"season{n:02d}-poster.jpg", f"season{n}-poster.jpg")):
                        title_stats["season_poster_missing"].append(os.path.join(d, sub))
    if title_stats["nfo_unparseable"]: fail("nfo_unparseable", title_stats["nfo_unparseable"][:20])
    if title_stats["no_tmdbid"]: fail("nfo_no_tmdbid", title_stats["no_tmdbid"][:50])
    if title_stats["no_title"]: warn("nfo_no_title", title_stats["no_title"][:50])
    if title_stats["season_poster_missing"]: fail("season_poster_missing", title_stats["season_poster_missing"][:20])
    genre_real, genre_white = [], []
    for t in title_stats["no_genre"]:
        (genre_white if any(w in t for w in WHITELIST["no_genre_titles"]) else genre_real).append(t)
    if genre_real: fail("nfo_no_genre", genre_real[:50])
    if genre_white: warn("whitelist_no_genre_series_movies", genre_white)
    # stats-only (v2): logo / actors / subtitles / avatars
    warn("stats_no_clearlogo", title_stats["no_clearlogo"])
    warn("stats_no_actors_in_title_nfo", title_stats["no_actors"][:50])
    warn("whitelist_person_no_avatar_known", WHITELIST["person_no_avatar_known"])
    subs = sum(1 for dp, dn, fn in os.walk(a.media) for f in fn
               if f.lower().endswith((".srt", ".ass", ".ssa", ".vtt")))

    # 5) Jellyfin API: STRM <-> items, empty stream info
    jf = {"items": None, "movie": None, "episode": None, "strm_no_item": [],
          "item_no_strm": [], "empty_stream_info": []}
    if not a.no_jf:
        try:
            items = jf_items(a.jf, a.jf_db)
            jf["items"] = len(items)
            jf["movie"] = sum(1 for i in items if i.get("Type") == "Movie")
            jf["episode"] = sum(1 for i in items if i.get("Type") == "Episode")
            def norm(p):
                if p and p.startswith(a.container_media + "/"):
                    return a.media + p[len(a.container_media):]
                return p
            item_paths = {norm(i.get("Path")) for i in items if i.get("Path")}
            strm_paths = {s["path"] for s in strms}
            jf["strm_no_item"] = sorted(strm_paths - item_paths)[:50]
            jf["item_no_strm"] = sorted(x for x in item_paths - strm_paths if x)[:50]
            jf["empty_stream_info"] = [i.get("Path") for i in items
                                       if not i.get("MediaStreams")][:50]
            jf["empty_stream_info_count"] = sum(1 for i in items if not i.get("MediaStreams"))
            if jf["strm_no_item"]: fail("strm_no_jellyfin_item", jf["strm_no_item"])
            if jf["item_no_strm"]: fail("jellyfin_item_no_strm", jf["item_no_strm"])
            if jf["empty_stream_info_count"]:
                fail("empty_stream_info", {"count": jf["empty_stream_info_count"],
                                           "sample": jf["empty_stream_info"][:10]})
        except Exception as e:
            fail("jellyfin_api_error", str(e)[:200])

    # 6) inc115 state: pending / failures / inbox
    state_info = {}
    try:
        st = json.load(open(a.state))
        state_info = {"backupload_pending": len(st.get("backupload_pending", [])),
                      "backupload_paused": os.path.exists("/opt/inc115/backupload_paused"),
                      "failures": {k: (v.get("count") if isinstance(v, dict) else v)
                                   for k, v in st.get("failures", {}).items()},
                      "inbox_parked": list(st.get("inbox_parked", {}).keys()),
                      "inbox_scraped_pending_move": list(st.get("inbox_scraped", {}).keys())}
        for k in state_info["failures"]:
            if any(w in k for w in WHITELIST["tmdb_no_match"]):
                warn("whitelist_tmdb_no_match_failure", k)
            else:
                warn("inc115_failure_candidate", k)
        if state_info["inbox_parked"]: warn("inbox_parked", state_info["inbox_parked"])
    except Exception as e:
        warn("state_unreadable", str(e)[:200])

    summary = {
        "inventory_videos": len(videos), "inventory_scanned_at": inv.get("scanned_at"),
        "strm_total": len(strms), "dead_pickcode": len(dead), "dup_pickcode": len(dup_pc),
        "inventory_no_strm": len(missing_strm),
        "ignored_pickcodes": len(ignored_pc),
        "ignored_no_strm": len(ignored_no_strm),
        "movie_titles": title_stats["movies"], "series_titles": title_stats["series"],
        "episode_thumb_missing": len(ep_thumb_missing),
        "episode_parse_fail": len(ep_parse_fail),
        "poster_missing": len(poster_missing), "fanart_missing": len(fanart_missing),
        "nfo_no_genre_real": len(genre_real), "nfo_no_genre_whitelist": len(genre_white),
        "nfo_no_tmdbid": len(title_stats["no_tmdbid"]),
        "season_poster_missing": len(title_stats["season_poster_missing"]),
        "subtitle_files": subs,
        "jellyfin_items": jf["items"], "jellyfin_movies": jf["movie"],
        "jellyfin_episodes": jf["episode"],
        "empty_stream_info": jf.get("empty_stream_info_count"),
        "backupload_pending": state_info.get("backupload_pending"),
        "fail_count": sum(1 for p in problems),
        "warn_count": len(warnings),
    }
    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "summary": summary, "problems": problems, "warnings": warnings,
              "state": state_info, "jellyfin": {k: v for k, v in jf.items()}}

    # diff vs previous
    new_problems = None
    if a.prev and os.path.exists(a.prev):
        try:
            prev = json.load(open(a.prev))
            prev_keys = {json.dumps(p, sort_keys=True, ensure_ascii=False) for p in prev.get("problems", [])}
            cur_keys = {json.dumps(p, sort_keys=True, ensure_ascii=False) for p in problems}
            new_problems = sorted(cur_keys - prev_keys)
            report["diff_vs_prev"] = {"new_problem_count": len(new_problems),
                                      "resolved_count": len(prev_keys - cur_keys)}
        except Exception as e:
            report["diff_vs_prev"] = {"error": str(e)[:120]}

    print(json.dumps(summary, ensure_ascii=False, indent=1))
    for p in problems:
        print("FAIL", p["kind"], str(p["detail"])[:300])
    for w in warnings:
        print("WARN", w["kind"], str(w["detail"])[:200])
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print("report ->", a.out)
    if problems or (new_problems):
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
