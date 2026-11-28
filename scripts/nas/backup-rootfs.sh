#!/usr/bin/env bash
# Sauvegarde du rootfs du NAS (disque système, hors RAID) vers le RAID md0.
# Source : scripts/nas/backup-rootfs.sh du dépôt, installé par scripts/deploy.sh
# en /usr/local/sbin/backup-rootfs.sh, lancé par /etc/cron.d/backup-rootfs.
#
# Journal : une ligne par passage, lue par nas-health (parse_rootfs_log) :
#   YYYY-MM-DD HH:MM:SS OK rootfs-YYYYmmdd-HHMMSS.tar.gz <taille>
#   YYYY-MM-DD HH:MM:SS ECHEC: <raison>
#
# Pas de notification ici : c'est nas-health qui signale une sauvegarde trop
# ancienne. Restauration : README, « Restoring the rootfs from an archive ».
set -euo pipefail

RAID_DEV="/dev/md0"
RAID_MNT="/srv/data"
DEST="$RAID_MNT/.nas-rootfs"
KEEP=4
LOCK="/run/backup-rootfs.lock"

# 0 si <device> est monté sur <mountpoint> d'après <mounts_file> (format
# /proc/mounts). L'ancien script ne vérifiait rien : un disque USB monté sur
# /srv/data recevait les archives à la place du RAID. Seule la dernière ligne
# du point de montage compte : un montage empilé masque ceux d'en dessous.
dest_on_md0() {
    awk -v mp="$2" -v dev="$3" '$2 == mp { d = $1 } END { exit d != dev }' "$1"
}

# Imprime, une par ligne, les archives rootfs-*.tar.gz de <dir> à supprimer :
# les plus anciennes au-delà de <keep>. Le nom horodaté trie dans l'ordre
# chronologique ; tout autre fichier est ignoré.
archives_to_prune() {
    local dir="$1" keep="$2" n i
    local -a all=()
    local f
    for f in "$dir"/rootfs-[0-9]*-[0-9]*.tar.gz; do
        [ -f "$f" ] && all+=("$f")
    done
    n=${#all[@]}
    i=0
    while [ $((n - i)) -gt "$keep" ]; do
        printf '%s\n' "${all[$i]}"
        i=$((i + 1))
    done
}

# log_line <OK|ECHEC> <message>
log_line() {
    if [ "$1" = "OK" ]; then
        printf '%s OK %s\n' "$(date '+%F %T')" "$2"
    else
        printf '%s ECHEC: %s\n' "$(date '+%F %T')" "$2"
    fi
}

# Sourcé par les tests unitaires : on s'arrête ici, avant le verrou et le tar.
if [ "${BACKUP_ROOTFS_LIB:-0}" = "1" ]; then
    return 0 2>/dev/null || exit 0
fi

echec() {
    log_line ECHEC "$*"
    exit 1
}

exec 9>"$LOCK" || echec "verrou $LOCK impossible à ouvrir"
flock -n 9 || echec "une sauvegarde est déjà en cours ($LOCK)"

dest_on_md0 /proc/mounts "$RAID_MNT" "$RAID_DEV" \
    || echec "$RAID_DEV n'est pas monté sur $RAID_MNT, sauvegarde refusée"

mkdir -p "$DEST" || echec "création de $DEST impossible"
# À chaque passage : l'archive contient /etc/shadow et les clés SSH.
chown root:root "$DEST" || echec "chown de $DEST impossible"
chmod 0700 "$DEST" || echec "chmod de $DEST impossible"
# Restes d'un passage tué (coupure, kill -9) : le verrou garantit qu'aucun
# autre passage n'est en train de les écrire.
rm -f "$DEST"/rootfs-*.tar.gz.partial

NAME="rootfs-$(date +%Y%m%d-%H%M%S).tar.gz"
PARTIAL="$DEST/$NAME.partial"
# Supprimé en cas d'échec ; après le renommage il n'existe plus.
trap 'rm -f "$PARTIAL"' EXIT
trap 'echec "interrompu"' INT TERM HUP

set +e
tar --one-file-system --numeric-owner --xattrs --acls -cpf - \
    --exclude=./swapfile --exclude='./tmp/*' --exclude='./var/tmp/*' \
    --exclude='./mnt/*' --exclude='./var/cache/apt/archives/*.deb' \
    -C / . | nice -n 19 ionice -c3 gzip -1 > "$PARTIAL"
rcs=("${PIPESTATUS[@]}")
set -e

# tar : 1 = « fichier modifié pendant la lecture », toléré sur un système vivant.
[ "${rcs[0]}" -le 1 ] || echec "tar a échoué (code ${rcs[0]})"
[ "${rcs[1]}" -eq 0 ] || echec "gzip a échoué (code ${rcs[1]})"
gzip -t "$PARTIAL" || echec "archive corrompue (gzip -t)"

mv "$PARTIAL" "$DEST/$NAME"
log_line OK "$NAME $(du -h "$DEST/$NAME" | cut -f1)"

archives_to_prune "$DEST" "$KEEP" | while IFS= read -r old; do
    rm -f -- "$old"
done
