#!/bin/sh
# Tests de scripts/nas/repliquer-pugin, sans réseau.
#
# Un faux rsync, placé en tête de PATH, simule le tirage : il remplit (ou
# non) le répertoire de destination, dernier argument. La cible distante vient
# de $REPLICATION_CONF/remote, config non suivie : le dépôt est public.
#
# Le contrat vérifié est celui de nas-health : la ligne de succès doit rester
# lisible par parse_replication_log, octet pour octet.
#
# figer-depot (REPLICATION_FIGER) n'est appelé qu'après un tirage qui passe
# les contrôles de vraisemblance, et son échec ne fait pas échouer le tirage.
# Par défaut les tests pointent vers un figer-depot absent : seuls les cas 4 à 6
# branchent le vrai.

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

FIGER="$TMP/figer-absent"
run() { # $1 = répertoire de conf, $2 = destination ; sortie dans $OUT, code dans $RC
    OUT=$(PATH="$TMP/bin:$PATH" FAKE_RSYNC_ARGS="$TMP/args" FAKE_RSYNC_EMPTY="${EMPTY:-0}" \
          REPLICATION_CONF="$1" REPLICATION_DEST="$2" NOTIFY=/bin/true \
          REPLICATION_FIGER="$FIGER" REPLICATION_INSTANTANES="$TMP/inst" \
          FIGER_LIBRE_MINI_KO=0 sh "$SCRIPT" 2>&1)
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
EMPTY=1
run "$TMP/conf" "$TMP/dest3"
EMPTY=0
if [ "$RC" -ne 0 ]; then pass; else fail "tirage vide : code 0"; fi
if printf '%s\n' "$OUT" | grep -q 'ECHEC.*config absent'; then pass; else fail "tirage vide : pas de « ECHEC … config absent » ($OUT)"; fi
case "$OUT" in *replique*) fail "tirage vide : ligne de succès imprimée" ;; *) pass ;; esac

JOUR=$(date +%F)

echo "--- 4. succès : figer-depot fige DEST dans INSTANTANES ---"
FIGER="$PWD/scripts/nas/figer-depot"
rm -rf "$TMP/inst"
run "$TMP/conf" "$TMP/dest4"
if [ "$RC" -eq 0 ]; then pass; else fail "code $RC au lieu de 0 : $OUT"; fi
if [ -d "$TMP/inst/$JOUR" ]; then pass; else fail "aucun instantané $TMP/inst/$JOUR ($OUT)"; fi
if [ "$(stat -c %i "$TMP/dest4/config")" = "$(stat -c %i "$TMP/inst/$JOUR/config" 2>/dev/null)" ]; then pass
else fail "l'instantané n'est pas un lien dur vers REPLICATION_DEST"; fi
case "$OUT" in *"instantane $JOUR fige"*) pass ;; *) fail "ligne de figer-depot absente du journal ($OUT)" ;; esac
got=$(parse_last)
if [ "$got" = "2" ]; then pass; else fail "la ligne de succès n'est plus la dernière lisible : $got (sortie : $OUT)"; fi

echo "--- 5. tirage vide : rien de figé ---"
rm -rf "$TMP/inst"
EMPTY=1
run "$TMP/conf" "$TMP/dest5"
EMPTY=0
if [ "$RC" -ne 0 ]; then pass; else fail "tirage vide : code 0"; fi
if [ -e "$TMP/inst" ]; then fail "tirage vide : figer-depot appelé ($(ls "$TMP/inst"))"; else pass; fi

echo "--- 6. figer-depot en échec : le tirage reste un succès ---"
printf '#!/bin/sh\necho "figer en panne" >&2\nexit 3\n' > "$TMP/figer-ko"
chmod +x "$TMP/figer-ko"
FIGER="$TMP/figer-ko"
run "$TMP/conf" "$TMP/dest6"
if [ "$RC" -eq 0 ]; then pass; else fail "figer-depot en échec : code $RC ($OUT)"; fi
got=$(parse_last)
if [ "$got" = "2" ]; then pass; else fail "figer-depot en échec : ligne de succès illisible : $got ($OUT)"; fi
FIGER="$TMP/figer-absent"

echo "--- 7. câblage, lu dans le CODE (commentaires retirés) ---"
# Les commentaires citent « --inplace » et « figer-depot » : une garde qui lirait
# le texte brut ne distinguerait pas la mise en garde de la chose.
code=$(grep -v '^[[:space:]]*#' "$SCRIPT")
# --inplace écrirait à travers les liens durs des instantanés et les
# corromprait tous d'un coup.
if printf '%s\n' "$code" | grep -q -- '--inplace'; then fail "--inplace dans le code de $SCRIPT"; else pass; fi
if grep -q 'NE JAMAIS AJOUTER --inplace' "$SCRIPT"; then pass; else fail "avertissement --inplace absent de $SCRIPT"; fi
if printf '%s\n' "$code" | grep -q 'FIGER'; then pass; else fail "figer-depot n'est pas appelé"; fi
# c>0 : si l'ancre disparaît, c vaut 0 et f>c serait toujours vrai.
ordre=$(printf '%s\n' "$code" | awk '/aucun instantane dans la copie/{c=NR} /"\$FIGER"/{f=NR} END{print (c>0 && f>c) ? "apres" : "avant"}')
if [ "$ordre" = "apres" ]; then pass; else fail "figer-depot appelé avant les contrôles de vraisemblance"; fi

echo
echo "repliquer-pugin: $PASS assertions OK, $FAIL échec(s)"
[ "$FAIL" -eq 0 ]
