#!/bin/sh
# Tests unitaires de la logique pure de scripts/nas/backup-rootfs.sh.
#
# Tourne sur l'hôte : aucun tar, aucun montage. Le script est sourcé avec
# BACKUP_ROOTFS_LIB=1, qui l'arrête avant le verrou et n'expose que
# dest_on_md0, archives_to_prune et log_line.
#
# Contexte : l'ancien script écrivait sur /srv/data sans vérifier ce qui y
# était monté ; un disque USB (/dev/sdd1) monté au même endroit recevait les
# archives à la place du RAID.

set -u
cd "$(dirname "$0")/.." || exit 1

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { echo "  [FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT INT TERM

lib() { # $@ = commande shell à exécuter avec la bibliothèque chargée
    bash -c 'BACKUP_ROOTFS_LIB=1 . scripts/nas/backup-rootfs.sh || exit 99; '"$1" _ "$@"
}

# Sans cela, un script absent ferait passer les cas « refusé » pour de bonnes raisons.
lib 'command -v dest_on_md0 && command -v archives_to_prune && command -v log_line' >/dev/null 2>&1 || {
    echo "scripts/nas/backup-rootfs.sh absent ou fonctions introuvables (dest_on_md0, archives_to_prune, log_line)" >&2
    exit 1
}

echo "--- 1. dest_on_md0 ---"
printf '%s\n' "/dev/sda1 / ext3 rw 0 0" "proc /proc proc rw 0 0" > "$TMP/mounts_none"
if lib 'dest_on_md0 "$2" /srv/data /dev/md0' "$TMP/mounts_none"; then
    fail "test_dest_not_on_md0_refused : /srv/data non monté accepté"
else pass; fi

printf '%s\n' "/dev/sda1 / ext3 rw 0 0" "/dev/md0 /srv/data ext4 rw 0 0" > "$TMP/mounts_md0"
if lib 'dest_on_md0 "$2" /srv/data /dev/md0' "$TMP/mounts_md0"; then
    pass
else fail "md0 monté sur /srv/data refusé"; fi

printf '%s\n' "/dev/sda1 / ext3 rw 0 0" "/dev/sdd1 /srv/data ext4 rw 0 0" > "$TMP/mounts_sdd"
if lib 'dest_on_md0 "$2" /srv/data /dev/md0' "$TMP/mounts_sdd"; then
    fail "/dev/sdd1 sur /srv/data accepté (le piège de l'ancien script)"
else pass; fi

printf '%s\n' "/dev/md0 /srv/data/sub ext4 rw 0 0" > "$TMP/mounts_sub"
if lib 'dest_on_md0 "$2" /srv/data /dev/md0' "$TMP/mounts_sub"; then
    fail "md0 monté sur un autre point accepté"
else pass; fi

# Montages empilés : seul le dernier montage sur /srv/data est visible.
printf '%s\n' "/dev/md0 /srv/data ext4 rw 0 0" "/dev/sdd1 /srv/data ext4 rw 0 0" > "$TMP/mounts_stack"
if lib 'dest_on_md0 "$2" /srv/data /dev/md0' "$TMP/mounts_stack"; then
    fail "md0 recouvert par /dev/sdd1 sur /srv/data accepté"
else pass; fi

printf '%s\n' "/dev/sdd1 /srv/data ext4 rw 0 0" "/dev/md0 /srv/data ext4 rw 0 0" > "$TMP/mounts_stack2"
if lib 'dest_on_md0 "$2" /srv/data /dev/md0' "$TMP/mounts_stack2"; then
    pass
else fail "md0 monté par-dessus /dev/sdd1 refusé"; fi

echo "--- 2. archives_to_prune ---"
mkdir "$TMP/six" "$TMP/three"
for d in 1 2 3 4 5 6; do : > "$TMP/six/rootfs-2026110$d-033000.tar.gz"; done
: > "$TMP/six/notes.txt"
got=$(lib 'archives_to_prune "$2" 4' "$TMP/six")
want=$(printf '%s\n' "$TMP/six/rootfs-20261101-033000.tar.gz" "$TMP/six/rootfs-20261102-033000.tar.gz")
if [ "$got" = "$want" ]; then pass; else fail "6 archives, garder 4 : obtenu [$got], attendu [$want]"; fi
case "$got" in *notes.txt*) fail "notes.txt proposé à la suppression" ;; *) pass ;; esac

# mtimes inversés (la plus ancienne par le nom est la plus récente sur
# disque) et un .partial : le tri reste sur le nom, le .partial jamais listé.
mkdir "$TMP/mtime"
i=6
for d in 1 2 3 4 5 6; do
    f="$TMP/mtime/rootfs-2026110$d-033000.tar.gz"
    : > "$f"
    touch -d "2026-11-2$i 03:30:00" "$f"
    i=$((i - 1))
done
: > "$TMP/mtime/rootfs-20261100-033000.tar.gz.partial"
got=$(lib 'archives_to_prune "$2" 4' "$TMP/mtime")
want=$(printf '%s\n' "$TMP/mtime/rootfs-20261101-033000.tar.gz" "$TMP/mtime/rootfs-20261102-033000.tar.gz")
if [ "$got" = "$want" ]; then pass; else fail "mtimes inversés : obtenu [$got], attendu [$want]"; fi
case "$got" in *.partial*) fail ".partial proposé à la suppression" ;; *) pass ;; esac

for d in 1 2 3; do : > "$TMP/three/rootfs-2026110$d-033000.tar.gz"; done
got=$(lib 'archives_to_prune "$2" 4' "$TMP/three")
if [ -z "$got" ]; then pass; else fail "3 archives, garder 4 : obtenu [$got], attendu rien"; fi

echo "--- 3. log_line ---"
line=$(lib 'log_line OK "rootfs-x.tar.gz 1.2G"')
if printf '%s\n' "$line" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8} OK rootfs-x.tar.gz 1.2G$'; then
    pass
else fail "log_line OK : [$line]"; fi

line=$(lib 'log_line ECHEC "tar a échoué"')
if printf '%s\n' "$line" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8} ECHEC: tar a échoué$'; then
    pass
else fail "log_line ECHEC : [$line]"; fi

echo "--- 4. contrat parse_rootfs_log ---"
got=$(lib 'log_line OK "rootfs-x.tar.gz 1.2G"' | python3 -B -c 'import sys; sys.path.insert(0,"scripts"); import nas_health; print(nas_health.parse_rootfs_log(sys.stdin.read()))')
if [ -n "$got" ] && [ "$got" != "None" ]; then pass; else fail "parse_rootfs_log sur log_line OK : $got"; fi

got=$(lib 'log_line ECHEC "x"' | python3 -B -c 'import sys; sys.path.insert(0,"scripts"); import nas_health; print(nas_health.parse_rootfs_log(sys.stdin.read()))')
if [ "$got" = "None" ]; then pass; else fail "parse_rootfs_log compte une ligne ECHEC : $got"; fi

echo
echo "backup-rootfs: $PASS assertions OK, $FAIL échec(s)"
[ "$FAIL" -eq 0 ]
