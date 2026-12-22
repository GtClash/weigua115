#!/bin/bash
# Weekly Jellyfin/115 third-copy backup. Runs on your backup host (NAS/home server) (installed as /opt/backup-jellyfin.sh).
# Pulls media-host over LAN ssh (backup-host root key authorized on media-host), packs to /mnt/sata/jellyfin-backup/.
# play115 is backed up from wherever it actually lives among the two
# machines this script can reach: the media-host (over ssh, packed only
# when the files exist there) and/or this backup host (local copy, only
# when present). MANIFEST.txt lists every component as present/absent
# and states the play115 coverage, so restore never has to guess. If
# play115 lives on a third machine, neither copy covers it: the
# manifest says so explicitly and that host needs its own backup.
# Success: appends OK line to backup.log. Failure: FAIL line + exit 1. Keeps last 8 archives.
set -u
umask 077
DEST=/mnt/sata/jellyfin-backup
LOG=$DEST/backup.log
TS=$(date +%Y%m%d-%H%M%S)
NAME=jellyfin-backup-$TS
VM=root@192.168.1.11  # TODO 改成你 Jellyfin/inc115 机器的局域网 IP
SSH="ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15"
# DEST must be on the mounted backup disk, not silently the root fs:
# set REQUIRE_MOUNT= (empty) only if DEST is intentionally local.
REQUIRE_MOUNT=${REQUIRE_MOUNT:-/mnt/sata}
if [ -n "$REQUIRE_MOUNT" ] && ! mountpoint -q "$REQUIRE_MOUNT"; then
  echo "$(date -Is) FAIL $NAME mount-missing $REQUIRE_MOUNT" >&2; exit 1
fi
mkdir -p "$DEST"
chmod 700 "$DEST"
# Random staging dir (0700) inside the 0700 DEST; trap removes it on
# any exit path so cookie/key copies never linger after a failure.
STAGE=$(mktemp -d "$DEST/.staging.XXXXXXXX") || { echo "$(date -Is) FAIL $NAME stage-mktemp" >> "$LOG"; exit 1; }
chmod 700 "$STAGE"
mkdir -p "$STAGE/backup-host"
cleanup_stage() { [ -n "${STAGE:-}" ] && rm -rf "$STAGE"; }
trap cleanup_stage EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
fail() { echo "$(date -Is) FAIL $NAME $1" >> "$LOG"; exit 1; }

# 1) media-host payload stream in ONE ssh session: online sqlite backup
#    of jellyfin.db into a random mktemp -d under /tmp (0700, DB 0600,
#    trap-cleaned on the remote side), then tar of media NFO/img/STRM,
#    JF config+metadata, inc115, units and the DB. Required paths must
#    exist; optional ones (proxy.txt, vendor/, inventory.json,
#    backupload_paused, and the play115 script/cookie/unit when play115
#    is deployed on the media-host) are packed only when present.
#    Component presence is reported on stderr as COMPONENT lines and
#    lands in MANIFEST.txt; the tar itself is stdout. The DB member is
#    "jellyfin-db-backup.db" at the root of mediahost.tar.gz (older
#    backups used tmp/jellyfin-db-backup.db; restore handles both).
nice -n 10 $SSH $VM 'bash -s' > "$STAGE/mediahost.tar.gz" 2> "$STAGE/mediahost.stderr" <<'REMOTE'
set -u
umask 077
tmpdir=$(mktemp -d /tmp/jellyfin-backup.XXXXXXXX) || exit 1
chmod 700 "$tmpdir"
trap 'rm -rf "$tmpdir"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
db="$tmpdir/jellyfin-db-backup.db"
DB="$db" python3 - <<'PYEOF' || exit 1
import sqlite3, os
src = sqlite3.connect("file:/opt/jellyfin/config/data/jellyfin.db?mode=ro", uri=True)
dst = sqlite3.connect(os.environ["DB"])
src.backup(dst); dst.close(); src.close()
print("db backup", os.path.getsize(os.environ["DB"]), file=__import__("sys").stderr)
PYEOF
chmod 600 "$db"
cd /
paths="opt/jellyfin/media opt/jellyfin/config opt/jellyfin/docker-compose.yml opt/inc115/inc115.py opt/inc115/inventory115.py opt/inc115/validate115.py opt/inc115/state.json opt/inc115/cookie.json opt/inc115/tmdb_key.txt etc/systemd/system/inc115.service etc/systemd/system/inc115.timer"
for p in $paths; do
  [ -e "$p" ] || { echo "missing required $p" >&2; exit 1; }
  echo "COMPONENT mediahost $p present" >&2
done
for p in opt/inc115/proxy.txt opt/inc115/vendor opt/inc115/inventory.json opt/inc115/backupload_paused opt/inc115/play115_token.txt opt/play115-proxy.py opt/play115-cookie.json opt/play115-vendor etc/systemd/system/play115-proxy.service etc/play115.env; do
  if [ -e "$p" ]; then
    paths="$paths $p"
    echo "COMPONENT mediahost $p present" >&2
  else
    echo "COMPONENT mediahost $p absent" >&2
  fi
done
echo "COMPONENT mediahost jellyfin-db-backup.db present" >&2
nice -n 10 tar czf - --exclude=opt/jellyfin/config/log --exclude=opt/jellyfin/config/data/jellyfin.db --exclude=opt/jellyfin/config/data/jellyfin.db-wal --exclude=opt/jellyfin/config/data/jellyfin.db-shm --exclude=opt/inc115/__pycache__ --exclude="opt/inc115/strm-backup-*" --exclude="opt/inc115/*.bak-*" --exclude="opt/inc115/*.log" $paths -C "$tmpdir" jellyfin-db-backup.db
REMOTE
rc=$?
if [ $rc -ne 0 ]; then cat "$STAGE/mediahost.stderr" >&2; fail "mediahost-tar"; fi
# Any non-COMPONENT stderr (tar warnings etc.) is shown, not swallowed.
grep -v '^COMPONENT ' "$STAGE/mediahost.stderr" >&2 || true
grep '^COMPONENT ' "$STAGE/mediahost.stderr" > "$STAGE/components.txt" || fail "mediahost-components"
rm -f "$STAGE/mediahost.stderr"
tar tzf "$STAGE/mediahost.tar.gz" >/dev/null || fail "mediahost-verify"
[ -s "$STAGE/mediahost.tar.gz" ] || fail "mediahost-empty"
tar tzf "$STAGE/mediahost.tar.gz" jellyfin-db-backup.db >/dev/null 2>&1 || fail "mediahost-db-missing"

# 2) Backup-host payload: play115 (when it lives here) + optional
#    Proxmox VM configs. Copy what exists, record what does not.
#    PVE_VMIDS is a space-separated list of VM ids whose `qm config`
#    should be saved (e.g. PVE_VMIDS="101 102" in the cron line or
#    environment); unset/empty = no VM configs. If `qm` is not
#    installed (not a Proxmox host), VM configs are skipped with a
#    manifest note instead of failing the whole backup.
PVE_VMIDS=${PVE_VMIDS:-}
if [ -n "$PVE_VMIDS" ]; then
  if command -v qm >/dev/null 2>&1; then
    for id in $PVE_VMIDS; do
      qm config "$id" > "$STAGE/backup-host/qm-$id.conf" 2>/dev/null || fail "qm-$id"
      echo "COMPONENT backup-host backup-host/qm-$id.conf present" >> "$STAGE/components.txt"
    done
  else
    echo "WARN PVE_VMIDS set but qm not found; skipping VM configs" >&2
    echo "COMPONENT backup-host backup-host/qm-config absent (qm not installed)" >> "$STAGE/components.txt"
  fi
fi
for f in /opt/play115-proxy.py /opt/play115-cookie.json /opt/play115-vendor /etc/systemd/system/play115-proxy.service /etc/play115.env; do
  if [ -e "$f" ]; then
    cp -a "$f" "$STAGE/backup-host/" || fail "backup-host-copy-$f"
    echo "COMPONENT backup-host backup-host/$(basename "$f") present" >> "$STAGE/components.txt"
  else
    echo "COMPONENT backup-host backup-host/$(basename "$f") absent" >> "$STAGE/components.txt"
  fi
done
[ -e "$STAGE/backup-host/play115-cookie.json" ] && chmod 600 "$STAGE/backup-host/play115-cookie.json"
[ -e "$STAGE/backup-host/play115.env" ] && chmod 600 "$STAGE/backup-host/play115.env"
# 3) MANIFEST: every component, present or absent, plus an explicit
#    play115 coverage verdict restore can branch on.
mh_play=0; bh_play=0
for p in opt/play115-proxy.py opt/play115-cookie.json etc/systemd/system/play115-proxy.service; do
  grep -qx "COMPONENT mediahost $p present" "$STAGE/components.txt" && mh_play=$((mh_play + 1))
done
for p in backup-host/play115-proxy.py backup-host/play115-cookie.json backup-host/play115-proxy.service; do
  grep -qx "COMPONENT backup-host $p present" "$STAGE/components.txt" && bh_play=$((bh_play + 1))
done
if [ $mh_play -eq 3 ] && [ $bh_play -eq 3 ]; then
  PLAY115_COVERAGE="complete (mediahost + backup-host)"
elif [ $mh_play -eq 3 ]; then
  PLAY115_COVERAGE="complete (mediahost)"
elif [ $bh_play -eq 3 ]; then
  PLAY115_COVERAGE="complete (backup-host)"
elif [ $mh_play -gt 0 ] || [ $bh_play -gt 0 ]; then
  PLAY115_COVERAGE="PARTIAL (mediahost $mh_play/3, backup-host $bh_play/3) - missing play115 files are NOT in this backup"
else
  PLAY115_COVERAGE="ABSENT - play115 is on neither mediahost nor backup-host; back up its actual host separately"
fi
{
  echo "backup: $NAME"
  echo "created: $(date -Is)"
  echo "contents: mediahost.tar.gz (paths relative to / on the media-host;"
  echo "          jellyfin-db-backup.db at its root is the online DB backup)"
  echo "          backup-host/ (files copied from this backup host)"
  echo "components:"
  sed 's/^COMPONENT /  /' "$STAGE/components.txt"
  echo "play115 coverage: $PLAY115_COVERAGE"
  echo "restore: read this manifest first; restore only components listed"
  echo "         present, on the machine they came from (mediahost tree ->"
  echo "         media-host, backup-host/ -> backup host / play115 host)."
  echo "         jellyfin-db-backup.db -> config/data/jellyfin.db (0600)."
  echo "note: cookie/key files inside keep 0600; archive dir is 0700 root-only."
} > "$STAGE/MANIFEST.txt"
rm -f "$STAGE/components.txt"
case "$PLAY115_COVERAGE" in
  complete*) ;;
  *) echo "WARN play115 coverage: $PLAY115_COVERAGE" >&2 ;;
esac

# 4) final archive + sha256 + verify
nice -n 10 tar czf "$DEST/$NAME.tar.gz" -C "$STAGE" . || fail "final-tar"
rm -rf "$STAGE"
cd "$DEST" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" && sha256sum -c "$NAME.tar.gz.sha256" >/dev/null || fail "sha256-verify"
COUNT=$(tar tzf "$DEST/$NAME.tar.gz" | wc -l)
tar tzf "$DEST/$NAME.tar.gz" ./mediahost.tar.gz >/dev/null 2>&1 || fail "inner-missing"
tar tzf "$DEST/$NAME.tar.gz" ./MANIFEST.txt >/dev/null 2>&1 || fail "manifest-missing"
SIZE=$(stat -c%s "$DEST/$NAME.tar.gz")
SHA=$(cut -d' ' -f1 "$DEST/$NAME.tar.gz.sha256")

# 5) retention: keep newest 8
ls -t "$DEST"/jellyfin-backup-*.tar.gz 2>/dev/null | tail -n +9 | while read -r old; do rm -f "$old" "$old.sha256"; done

echo "$(date -Is) OK file=$NAME.tar.gz count=$COUNT size=$SIZE sha256=$SHA play115=\"$PLAY115_COVERAGE\"" >> "$LOG"
echo "OK $NAME.tar.gz size=$SIZE count=$COUNT sha256=$SHA play115=\"$PLAY115_COVERAGE\""
