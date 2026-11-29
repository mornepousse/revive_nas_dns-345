#!/bin/sh
# Tests de scripts/nas/figer-depot, sans NAS.
#
# Un faux miroir dans un répertoire temporaire ; DEST, INSTANTANES, NOTIFY et
# FIGER_LIBRE_MINI_KO sont surchargés. Le contrat central : un instantané
# daté par liens durs (même inode que le miroir), quatorze conservés, et un
# code de sortie toujours nul — figer-depot ne doit jamais faire échouer le
# tirage qui l'appelle.

set -u
cd "$(dirname "$0")/.." || exit 1

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { echo "  [FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT=scripts/nas/figer-depot
[ -f "$SCRIPT" ] || { echo "$SCRIPT absent" >&2; exit 1; }

TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT INT TERM

D="$TMP/depot"
I="$TMP/instantanes"
mkdir -p "$D/snapshots"
echo "config" > "$D/config"
echo "paquet-a" > "$D/snapshots/a"
echo "paquet-b" > "$D/snapshots/b"

# Faux notify.sh : note ses appels.
cat > "$TMP/notify" <<'EOF'
#!/bin/sh
echo "$1|$2" >> "$NOTIFY_LOG"
EOF
chmod +x "$TMP/notify"
: > "$TMP/appels"

figer() { # $1 = miroir ; sortie dans $OUT, code dans $RC
    OUT=$(DEST="$1" INSTANTANES="$I" NOTIFY="$TMP/notify" NOTIFY_LOG="$TMP/appels" \
          FIGER_LIBRE_MINI_KO="${LIBRE:-0}" sh "$SCRIPT" 2>&1)
    RC=$?
}
ndirs() { find "$I" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' '; }

JOUR=$(date +%F)

echo "--- 1. instantané du jour ---"
figer "$D"
if [ "$RC" -eq 0 ]; then pass; else fail "code $RC : $OUT"; fi
if [ -d "$I/$JOUR" ]; then pass; else fail "$I/$JOUR absent ($OUT)"; fi
if [ "$(cat "$I/$JOUR/snapshots/a" 2>/dev/null)" = "paquet-a" ]; then pass; else fail "contenu non figé"; fi
ino_m=$(stat -c %i "$D/snapshots/a")
ino_i=$(stat -c %i "$I/$JOUR/snapshots/a" 2>/dev/null)
if [ "$ino_m" = "$ino_i" ]; then pass; else fail "pas un lien dur : inode $ino_m vs $ino_i"; fi
if [ "$(stat -c %i "$D/config")" = "$(stat -c %i "$I/$JOUR/config" 2>/dev/null)" ]; then pass
else fail "config : pas un lien dur"; fi
case "$OUT" in *"instantane $JOUR fige"*) pass ;; *) fail "pas de ligne de compte rendu ($OUT)" ;; esac
if [ -s "$TMP/appels" ]; then fail "alerte sur un gel réussi : $(cat "$TMP/appels")"; else pass; fi

echo "--- 2. les octets survivent au --delete du miroir ---"
rm -f "$D/snapshots/b"
if [ "$(cat "$I/$JOUR/snapshots/b" 2>/dev/null)" = "paquet-b" ]; then pass; else fail "paquet-b perdu avec le miroir"; fi
echo "paquet-b" > "$D/snapshots/b"

echo "--- 3. idempotent dans la journée ---"
figer "$D"
if [ "$(ndirs)" = "1" ]; then pass; else fail "$(ndirs) répertoires après deux passages"; fi

echo "--- 4. rotation à 14 ---"
i=1
while [ "$i" -le 20 ]; do
    mkdir -p "$I/2026-01-$(printf '%02d' "$i")"
    i=$((i + 1))
done
mkdir -p "$I/a-garder"   # nom non daté : jamais compté ni effacé
figer "$D"
n=$(find "$I" -mindepth 1 -maxdepth 1 -type d -name '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' | wc -l | tr -d ' ')
if [ "$n" = "14" ]; then pass; else fail "$n instantanés datés conservés, attendu 14"; fi
if [ -d "$I/$JOUR" ]; then pass; else fail "le plus récent a été effacé"; fi
if [ -d "$I/2026-01-01" ]; then fail "le plus ancien n'a pas été effacé"; else pass; fi
if [ -d "$I/2026-01-08" ]; then pass; else fail "2026-01-08 effacé (13 plus récents attendus)"; fi
if [ -d "$I/a-garder" ]; then pass; else fail "répertoire non daté effacé"; fi
rm -rf "$I/a-garder"

echo "--- 5. .partiel orphelin nettoyé ---"
# Nom trié EN DERNIER : seule la ligne de nettoyage peut le retirer, pas la rotation.
mkdir -p "$I/2099-01-01.partiel"
figer "$D"
if [ -d "$I/2099-01-01.partiel" ]; then fail ".partiel orphelin laissé"; else pass; fi

echo "--- 6. miroir absent : alerte, code 0, rien de figé ---"
rm -rf "$I"; : > "$TMP/appels"
figer "$TMP/inexistant"
if [ "$RC" -eq 0 ]; then pass; else fail "miroir absent : code $RC"; fi
if [ -d "$I/$JOUR" ]; then fail "miroir absent : instantané créé"; else pass; fi
if grep -q '^error|' "$TMP/appels"; then pass; else fail "miroir absent : aucune alerte"; fi

echo "--- 7. espace libre insuffisant : alerte, code 0, rien de figé ---"
rm -rf "$I"; : > "$TMP/appels"
LIBRE=999999999999
figer "$D"
LIBRE=0
if [ "$RC" -eq 0 ]; then pass; else fail "disque plein : code $RC"; fi
if [ -d "$I/$JOUR" ]; then fail "disque plein : instantané créé"; else pass; fi
if grep -q '^error|.*libres' "$TMP/appels"; then pass; else fail "disque plein : aucune alerte ($(cat "$TMP/appels"))"; fi

echo
echo "figer-depot: $PASS assertions OK, $FAIL échec(s)"
[ "$FAIL" -eq 0 ]
