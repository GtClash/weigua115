#!/bin/bash
# Weekly Jellyfin/115 third-copy backup. Runs on your backup host (e.g. PVE/NAS) (installed as /opt/backup-jellyfin.sh).
# Pulls media-host over LAN ssh (PVE root key authorized on media-host), packs to /mnt/sata/jellyfin-backup/.
# Success: appends OK line to backup.log. Failure: FAIL line + exit 1. Keeps last 8 archives.
set -u
DEST=/mnt/sata/jellyfin-backup
LOG=$DEST/backup.log
TS=$(date +%Y%m%d-%H%M%S)
NAME=jellyfin-backup-$TS
STAGE=$DEST/.staging-$TS
VM=root@192.168.1.11  # TODO 改成你 Jellyfin/inc115 机器的局域网 IP
SSH="ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15"
mkdir -p "$DEST" "$STAGE/mediahost" "$STAGE/pve"
chmod 700 "$DEST"
fail() { echo "$(date -Is) FAIL $NAME $1" >> "$LOG"; rm -rf "$STAGE"; exit 1; }

# 1) media-host: online sqlite backup of jellyfin.db first (no container stop)
$SSH $VM 'python3 - <<PYEOF
import sqlite3, os
src = sqlite3.connect("file:/opt/jellyfin/config/data/jellyfin.db?mode=ro", uri=True)
dst = sqlite3.connect("/tmp/jellyfin-db-backup.db")
src.backup(dst); dst.close(); src.close()
print("db backup", os.path.getsize("/tmp/jellyfin-db-backup.db"))
PYEOF' || fail "db-backup"

# 2) media-host payload stream (media NFO/img/STRM, JF config+metadata, inc115, units)
nice -n 10 $SSH $VM 'nice -n 10 tar czf - \
  --exclude=opt/jellyfin/config/log \
  --exclude=opt/jellyfin/config/data/jellyfin.db \
  --exclude=opt/jellyfin/config/data/jellyfin.db-wal \
  --exclude=opt/jellyfin/config/data/jellyfin.db-shm \
  --exclude=opt/inc115/__pycache__ \
  --exclude="opt/inc115/strm-backup-*" \
  --exclude="opt/inc115/*.bak-*" \
  --exclude="opt/inc115/*.log" \
  -C / opt/jellyfin/media opt/jellyfin/config opt/jellyfin/docker-compose.yml \
        opt/inc115/inc115.py opt/inc115/inventory115.py opt/inc115/validate115.py \
        opt/inc115/state.json opt/inc115/cookie.json opt/inc115/tmdb_key.txt \
        opt/inc115/proxy.txt opt/inc115/vendor \
        opt/inc115/inventory.json \
        etc/systemd/system/inc115.service etc/systemd/system/inc115.timer \
  -C /tmp jellyfin-db-backup.db 2>/dev/null' > "$STAGE/mediahost.tar.gz" || fail "mediahost-tar"
$SSH $VM 'rm -f /tmp/jellyfin-db-backup.db' || true
[ -s "$STAGE/mediahost.tar.gz" ] || fail "mediahost-empty"

# 3) PVE payload: play115 + units + VM configs
# TODO 改成你的 VM id，非 PVE 可整段删掉下面一行
for id in 102; do qm config $id > "$STAGE/pve/qm-$id.conf" 2>/dev/null || fail "qm-$id"; done
cp -a /opt/play115-proxy.py /opt/play115-cookie.json "$STAGE/pve/" || fail "play115-copy"
cp -a /etc/systemd/system/play115-proxy.service "$STAGE/pve/" 2>/dev/null || true
chmod 600 "$STAGE/pve/play115-cookie.json"
cat > "$STAGE/MANIFEST.txt" <<EOF
backup: $NAME
created: $(date -Is)
contents: mediahost.tar.gz (jellyfin media/config/metadata, db online-backup, inc115+state+inventory, units)
          pve/ (play115 scripts+cookie 0600, play115 units, qm config)
restore: tar xzf $NAME.tar.gz; mediahost tree paths are relative to / ; jellyfin-db-backup.db -> config/data/jellyfin.db
note: cookie/key files inside keep 0600; archive dir is 0700 root-only.
EOF

# 4) final archive + sha256 + verify
nice -n 10 tar czf "$DEST/$NAME.tar.gz" -C "$STAGE" . || fail "final-tar"
rm -rf "$STAGE"
cd "$DEST" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" && sha256sum -c "$NAME.tar.gz.sha256" >/dev/null || fail "sha256-verify"
COUNT=$(tar tzf "$DEST/$NAME.tar.gz" | wc -l)
INNER=$(tar tzf "$DEST/$NAME.tar.gz" ./mediahost.tar.gz >/dev/null 2>&1 && echo ok)
SIZE=$(stat -c%s "$DEST/$NAME.tar.gz")
SHA=$(cut -d' ' -f1 "$DEST/$NAME.tar.gz.sha256")

# 5) retention: keep newest 8
ls -t "$DEST"/jellyfin-backup-*.tar.gz 2>/dev/null | tail -n +9 | while read -r old; do rm -f "$old" "$old.sha256"; done

echo "$(date -Is) OK file=$NAME.tar.gz count=$COUNT size=$SIZE sha256=$SHA" >> "$LOG"
echo "OK $NAME.tar.gz size=$SIZE count=$COUNT sha256=$SHA"
