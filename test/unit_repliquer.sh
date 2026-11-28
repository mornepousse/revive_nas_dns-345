#!/bin/sh
# Tests de scripts/nas/repliquer-pugin, sans réseau.
#
# Un faux rsync, placé en tête de PATH, simule le tirage : il remplit (ou
# non) le répertoire de destination, dernier argument. La cible distante vient
# de $REPLICATION_CONF/remote, config non suivie : le dépôt est public.
#
# Le contrat vérifié est celui de nas-health : la ligne de succès doit rester
# lisible par parse_replication_log, octet pour octet.

set -u
cd "$(dirname "$0")/.." || exit 1

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { echo "  [FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT=scripts/nas/repliquer-pugin
[ -f "$SCRIPT" ] || { echo "$SCRIPT absent" >&2; exit 1; }

TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT INT TERM

mkdir -p "$TMP/bin" "$TMP/conf"
cat > "$TMP/bin/rsync" <<'EOF'
#!/bin/sh
# Faux rsync : note ses arguments, remplit la destination (dernier argument)
# sauf si FAKE_RSYNC_EMPTY=1.
for a; do last=$a; done
printf '%s\n' "$*" > "$FAKE_RSYNC_ARGS"
[ "${FAKE_RSYNC_EMPTY:-0}" = "1" ] && exit 0
mkdir -p "$last/snapshots"
echo "depot" > "$last/config"
: > "$last/snapshots/a"
: > "$last/snapshots/b"
exit 0
EOF
chmod +x "$TMP/bin/rsync"
echo 'REMOTE=user@example.invalid:' > "$TMP/conf/remote"

run() { # $1 = répertoire de conf, $2 = destination ; sortie dans $OUT, code dans $RC
    OUT=$(PATH="$TMP/bin:$PATH" FAKE_RSYNC_ARGS="$TMP/args" \
          REPLICATION_CONF="$1" REPLICATION_DEST="$2" NOTIFY=/bin/true \
          sh "$SCRIPT" 2>&1)
    RC=$?
}

parse_last() { # dernière ligne de $OUT -> "[(epoch, n, octets)]" ou autre
    printf '%s\n' "$OUT" | tail -1 | python3 -B -c '
import sys; sys.path.insert(0, "scripts"); import nas_health
e = nas_health.parse_replication_log(sys.stdin.read())
print(e[-1][1] if e else "AUCUNE")'
}

echo "--- 1. succès ---"
run "$TMP/conf" "$TMP/dest1"
if [ "$RC" -eq 0 ]; then pass; else fail "code $RC au lieu de 0 : $OUT"; fi
got=$(parse_last)
if [ "$got" = "2" ]; then pass; else fail "parse_replication_log sur la dernière ligne : $got (sortie : $OUT)"; fi
if grep -q 'user@example.invalid: ' "$TMP/args"; then pass; else fail "REMOTE non transmis à rsync : $(cat "$TMP/args")"; fi
if grep -q "$TMP/dest1/\$" "$TMP/args"; then pass; else fail "destination non transmise à rsync : $(cat "$TMP/args")"; fi

echo "--- 2. config remote absente ---"
mkdir -p "$TMP/conf_vide"
run "$TMP/conf_vide" "$TMP/dest2"
if [ "$RC" -ne 0 ]; then pass; else fail "sans remote : code 0"; fi
case "$OUT" in *ECHEC*) pass ;; *) fail "sans remote : aucune ligne ECHEC ($OUT)" ;; esac
case "$OUT" in *replique*) fail "sans remote : ligne de succès imprimée ($OUT)" ;; *) pass ;; esac
[ -e "$TMP/dest2" ] && fail "sans remote : rsync lancé quand même" || pass

echo "--- 3. tirage vide ---"
OUT=$(PATH="$TMP/bin:$PATH" FAKE_RSYNC_ARGS="$TMP/args" FAKE_RSYNC_EMPTY=1 \
      REPLICATION_CONF="$TMP/conf" REPLICATION_DEST="$TMP/dest3" NOTIFY=/bin/true \
      sh "$SCRIPT" 2>&1)
RC=$?
if [ "$RC" -ne 0 ]; then pass; else fail "tirage vide : code 0"; fi
if printf '%s\n' "$OUT" | grep -q 'ECHEC.*config absent'; then pass; else fail "tirage vide : pas de « ECHEC … config absent » ($OUT)"; fi
case "$OUT" in *replique*) fail "tirage vide : ligne de succès imprimée" ;; *) pass ;; esac

echo
echo "repliquer-pugin: $PASS assertions OK, $FAIL échec(s)"
[ "$FAIL" -eq 0 ]
