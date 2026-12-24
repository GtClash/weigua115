#!/usr/bin/env python3
"""Acceptance validator for the 115 + Jellyfin library.

Read-only toward 115 (never talks to it) and the media tree; the only
writes are its report JSON and a temp Jellyfin ApiKey row (inserted,
deleted afterwards, deletion verified for that token only). Run it
after FastSTRM probing has finished: empty stream info is a FAIL,
so probing-in-progress items will (correctly) fail until probed.
Inputs: inventory json (from inventory115.py), local media dir, Jellyfin API, inc115 state.
Output: summary + detail JSON; diff vs previous report; exit 1 on FAIL or
new problems vs previous run, else 0.
The detail report is written by default to
/opt/inc115/validate-report.json (--out PATH to change it, --out ''
to skip writing); the summary is always printed either way.

Missing episode thumbs / season posters are WARN, never FAIL: this
validator is offline (it never talks to 115 or TMDB and needs no
TMDB key), and neither the episode NFO nor tvshow.nfo records
whether TMDB had a still/poster, so from local files alone a missing
thumb/poster cannot be distinguished between "TMDB has no image"
(inc115 logs a skip and writes nothing) and "TMDB has one but the
download failed / has not happened yet". Failing on it would fail
every library with a genuinely image-less episode/season forever.
Instead the two cases are split as far as local data allows: paths
matching the WHITELIST known-no-image lists below are reported as
known TMDB-no-image, everything else as missing-unverified, both
WARN with counts in the summary. To clear the unverified list, check
TMDB for those episodes/seasons: whitelist the ones TMDB truly has
no image for, and re-scrape (or hand-place) the rest.
"""
import argparse, json, os, re, secrets, sqlite3, sys, time, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

# Known exceptions: reported as WHITELIST/WARN, never FAIL.
WHITELIST = {
    "no_genre_titles": [],  # 例外清单按你库实际情况逐项填（空串会匹配一切，勿填）
    "tmdb_no_match": [],    # 已知 TMDB 无匹配片名，逐项填
    "person_no_avatar_known": 0,  # 按你库的实际情况填
    # 已核对 TMDB 确实没有剧照/季海报的条目（路径子串，如片名）：
    # 命中报 WARN「已知 TMDB 无图」；未命中的缺图报 WARN
    # 「缺图未核实」——本工具离线、无 TMDB 数据，分不清是 TMDB
    # 无图还是应有未下，所以缺缩略图/季海报一律不判 FAIL
    # （见文件头说明）。
    "episode_thumb_tmdb_no_still": [],
    "season_poster_tmdb_no_poster": [],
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

def _jf_connect(db_path):
    con = sqlite3.connect(db_path, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con

def jf_items(base, db_path):
    """Temp ApiKey via DB insert -> GET items -> delete key -> verify 0.

    The key name carries a random suffix and cleanup deletes only this
    run's token, so concurrent validator runs never delete each other's
    key. Only stale keys older than 24h (left by a crashed run; a leaked
    temp key is a live Jellyfin credential) are cleaned up front.
    Requests use a no-proxy opener: the temp key must never travel
    through an environment HTTP(S)_PROXY.
    """
    token = secrets.token_hex(32)
    key_name = "validate115-temp-" + secrets.token_hex(4)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    stale_before = time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))
    con = _jf_connect(db_path)
    try:
        stale = con.execute(
            "DELETE FROM ApiKeys WHERE Name LIKE 'validate115-temp%' "
            "AND DateCreated < ?", (stale_before,)).rowcount
        if stale:
            print(f"WARN cleaned {stale} stale validate115-temp ApiKey(s)",
                  file=sys.stderr)
        con.execute("INSERT INTO ApiKeys (DateCreated, DateLastActivity, Name, AccessToken) VALUES (?,?,?,?)",
                    (now, now, key_name, token))
        con.commit()
    finally:
        con.close()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        items, start, total = [], 0, None
        while True:
            q = urllib.parse.urlencode({
                "Recursive": "true", "IncludeItemTypes": "Movie,Episode",
                "Fields": "Path,MediaStreams,Genres,ProviderIds",
                "Limit": "1000", "StartIndex": str(start)})
            req = urllib.request.Request(base + "/Items?" + q,
                                         headers={"Authorization": f'MediaBrowser Token="{token}"'})
            with opener.open(req, timeout=120) as r:
                data = json.load(r)
            page = data.get("Items", [])
            items += page
            total = data.get("TotalRecordCount")
            if not page or (total is not None and len(items) >= total):
                break
            start += len(page)
        if total is not None and len(items) < total:
            raise RuntimeError(f"Jellyfin items incomplete {len(items)}/{total}")
        return items
    finally:
        # Delete only this run's key (matched by its unique token, so a
        # concurrent run's key is untouched) and verify; retry once.
        # If it still cannot be removed, raise: a leaked temp key is a
        # live credential, so the run must FAIL, not report success.
        left, last_err = -1, None
        for attempt in (1, 2):
            try:
                con = _jf_connect(db_path)
                try:
                    con.execute(
                        "DELETE FROM ApiKeys WHERE AccessToken=?", (token,))
                    con.commit()
                    left = con.execute(
                        "SELECT COUNT(*) FROM ApiKeys WHERE AccessToken=?",
                        (token,)).fetchone()[0]
                finally:
                    con.close()
            except Exception as e:
                last_err = e
                print("WARN temp ApiKey delete failed", attempt, e, file=sys.stderr)
            if left == 0:
                break
        if left != 0:
            raise RuntimeError(
                f"temp ApiKey {key_name} could not be deleted "
                f"(left={left}, error={last_err}); revoke it in the "
                "Jellyfin dashboard")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inventory", default="/opt/inc115/inventory.json")
    ap.add_argument("--media", default="/opt/jellyfin/media")
    ap.add_argument("--state", default="/opt/inc115/state.json")
    ap.add_argument("--jf", default="http://127.0.0.1:8096")
    ap.add_argument("--jf-db", default="/opt/jellyfin/config/data/jellyfin.db")
    ap.add_argument("--container-media", default="/media")
    ap.add_argument("--out", default="/opt/inc115/validate-report.json",
                    help="detail report JSON path "
                         "(default: /opt/inc115/validate-report.json; "
                         "pass --out '' to skip writing the report)")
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
    # Missing thumbs: WARN only, split known-TMDB-no-still (whitelist)
    # vs unverified -- offline, the two cannot be told apart locally
    # (see module docstring), so this must not FAIL.
    def split_known_no_image(paths, whitelist_key):
        known, unverified = [], []
        for p in paths:
            (known if any(w and w in p for w in WHITELIST[whitelist_key])
             else unverified).append(p)
        return known, unverified
    thumb_known, thumb_unverified = split_known_no_image(
        ep_thumb_missing, "episode_thumb_tmdb_no_still")
    if thumb_known:
        warn("episode_thumb_missing_tmdb_no_still_whitelist", thumb_known[:50])
    if thumb_unverified:
        warn("episode_thumb_missing_unverified_note",
             "cannot distinguish TMDB-no-still from should-have-but-not-"
             "downloaded offline; WARN not FAIL -- check TMDB, whitelist "
             "known no-still titles in WHITELIST, re-scrape the rest")
        warn("episode_thumb_missing_unverified", thumb_unverified[:50])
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
                # nested collection folder: descend one level if no strm here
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
    # Missing season posters: WARN only, same reasoning as episode
    # thumbs above (TMDB-no-poster vs not-downloaded is not locally
    # distinguishable offline).
    season_known, season_unverified = split_known_no_image(
        title_stats["season_poster_missing"], "season_poster_tmdb_no_poster")
    if season_known:
        warn("season_poster_missing_tmdb_no_poster_whitelist", season_known[:20])
    if season_unverified:
        warn("season_poster_missing_unverified_note",
             "cannot distinguish TMDB-no-poster from should-have-but-not-"
             "downloaded offline; WARN not FAIL -- check TMDB, whitelist "
             "known no-poster seasons in WHITELIST, re-scrape the rest")
        warn("season_poster_missing_unverified", season_unverified[:20])
    genre_real, genre_white = [], []
    for t in title_stats["no_genre"]:
        (genre_white if any(w and w in t for w in WHITELIST["no_genre_titles"]) else genre_real).append(t)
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
            if any(w and w in k for w in WHITELIST["tmdb_no_match"]):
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
        "episode_thumb_missing_tmdb_no_still_whitelist": len(thumb_known),
        "episode_thumb_missing_unverified": len(thumb_unverified),
        "episode_parse_fail": len(ep_parse_fail),
        "poster_missing": len(poster_missing), "fanart_missing": len(fanart_missing),
        "nfo_no_genre_real": len(genre_real), "nfo_no_genre_whitelist": len(genre_white),
        "nfo_no_tmdbid": len(title_stats["no_tmdbid"]),
        "season_poster_missing": len(title_stats["season_poster_missing"]),
        "season_poster_missing_tmdb_no_poster_whitelist": len(season_known),
        "season_poster_missing_unverified": len(season_unverified),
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
        parent = os.path.dirname(os.path.abspath(a.out))
        os.makedirs(parent, exist_ok=True)
        # 0600: report lists titles/paths/pickcode-adjacent detail.
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        os.chmod(a.out, 0o600)
        print("report ->", a.out)
    if problems or (new_problems):
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
