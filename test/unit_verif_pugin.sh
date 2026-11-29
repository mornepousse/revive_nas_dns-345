#!/bin/sh
# Tests de scripts/nas/verif-pugin, sans réseau extérieur.
#
# La cible vient de $VERIF_CONF/remote (même fichier non suivi que
# repliquer-pugin) ; ici REMOTE pointe vers 127.0.0.1 et VERIF_PORT vers un
# port local : ouvert (écouteur Python lancé par le test) ou fermé. Un faux
# notify.sh note ses appels. Contrat : deux échecs consécutifs donnent une
# alerte, une seule par panne (réarmée toutes les 24 h), un message au retour,
# et un code de sortie nul dès que la config est lisible.

set -u
cd "$(dirname "$0")/.." || exit 1

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { echo "  [FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT=scripts/nas/verif-pugin
[ -f "$SCRIPT" ] || { echo "$SCRIPT absent" >&2; exit 1; }

TMP=$(mktemp -d) || exit 1
ECOUTEUR=
trap '[ -n "$ECOUTEUR" ] && kill "$ECOUTEUR" 2>/dev/null; rm -rf "$TMP"' EXIT INT TERM

mkdir -p "$TMP/conf" "$TMP/conf2" "$TMP/conf_vide"
echo 'REMOTE=user@127.0.0.1:' > "$TMP/conf/remote"
echo 'REMOTE=user@127.0.0.1:/un/chemin' > "$TMP/conf2/remote"

cat > "$TMP/notify" <<'EOF'
#!/bin/sh
echo "$1|$3|$2" >> "$NOTIFY_LOG"
EOF
chmod +x "$TMP/notify"

# Port ouvert : un écouteur local qui écrit son port puis accepte sans fin.
python3 -c '
import socket, sys
s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(16)
open(sys.argv[1] + ".tmp", "w").write(str(s.getsockname()[1]))
import os; os.rename(sys.argv[1] + ".tmp", sys.argv[1])
while True:
    c, _ = s.accept(); c.close()
' "$TMP/port_ouvert" &
ECOUTEUR=$!
i=0
while [ ! -s "$TMP/port_ouvert" ] && [ "$i" -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
OUVERT=$(cat "$TMP/port_ouvert" 2>/dev/null)
[ -n "$OUVERT" ] || { echo "écouteur de test non démarré" >&2; exit 1; }
# Port fermé : réservé puis relâché.
FERME=$(python3 -c '
import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')

E="$TMP/etat/etat"
sonde() { # $1 = port, $2 = conf (défaut $TMP/conf) ; sortie dans $OUT, code dans $RC
    OUT=$(VERIF_CONF="${2:-$TMP/conf}" VERIF_PORT="$1" VERIF_ETAT="$E" \
          NOTIFY="$TMP/notify" NOTIFY_LOG="$TMP/appels" sh "$SCRIPT" 2>&1)
    RC=$?
}
appels() { wc -l < "$TMP/appels" | tr -d ' '; }
reset() { rm -rf "$TMP/etat"; : > "$TMP/appels"; }

echo "--- 1. serveur joignable : silence ---"
reset
sonde "$OUVERT"
if [ "$RC" -eq 0 ]; then pass; else fail "code $RC : $OUT"; fi
if [ "$(appels)" = "0" ]; then pass; else fail "alerte alors que le port répond : $(cat "$TMP/appels")"; fi
if [ "$(cat "$E" 2>/dev/null)" = "0 0" ]; then pass; else fail "état $(cat "$E" 2>/dev/null) au lieu de « 0 0 »"; fi

echo "--- 2. deux échecs : une alerte, puis aucun doublon ---"
reset
sonde "$FERME"
if [ "$RC" -eq 0 ]; then pass; else fail "premier échec : code $RC ($OUT)"; fi
if [ "$(appels)" = "0" ]; then pass; else fail "premier échec : alerte prématurée"; fi
sonde "$FERME"
if [ "$(appels)" = "1" ]; then pass; else fail "second échec : $(appels) alerte(s) au lieu de 1"; fi
if grep -q "^error|nas|.*ne repond plus" "$TMP/appels"; then pass; else fail "alerte mal formée : $(cat "$TMP/appels")"; fi
sonde "$FERME"
sonde "$FERME"
if [ "$(appels)" = "1" ]; then pass; else fail "quatrième échec : $(appels) alertes, doublon"; fi

echo "--- 3. retour : un message, état remis à zéro ---"
sonde "$OUVERT"
if [ "$(appels)" = "2" ]; then pass; else fail "retour : $(appels) appels au lieu de 2"; fi
if tail -1 "$TMP/appels" | grep -q "^info|nas|.*repond de nouveau"; then pass; else fail "retour : $(tail -1 "$TMP/appels")"; fi
if [ "$(cat "$E" 2>/dev/null)" = "0 0" ]; then pass; else fail "retour : état $(cat "$E" 2>/dev/null)"; fi
sonde "$OUVERT"
if [ "$(appels)" = "2" ]; then pass; else fail "après le retour : message répété"; fi

echo "--- 4. un seul échec puis retour : aucun message ---"
reset
sonde "$FERME"
sonde "$OUVERT"
if [ "$(appels)" = "0" ]; then pass; else fail "échec isolé : $(cat "$TMP/appels")"; fi

echo "--- 5. état corrompu : la sonde ne se tait pas ---"
reset
mkdir -p "$TMP/etat"
printf 'abc def\n' > "$E"
sonde "$FERME"
if [ "$RC" -eq 0 ]; then pass; else fail "état corrompu : code $RC ($OUT)"; fi
if [ "$(cat "$E" 2>/dev/null)" = "1 0" ]; then pass; else fail "état corrompu : $(cat "$E" 2>/dev/null) au lieu de « 1 0 »"; fi

echo "--- 6. panne longue : réarmement toutes les 24 h ---"
reset
i=1
while [ "$i" -le 25 ]; do sonde "$FERME"; i=$((i + 1)); done
if [ "$(appels)" = "2" ]; then pass; else fail "25 échecs : $(appels) alertes au lieu de 2"; fi

echo "--- 7. REMOTE avec chemin : hôte bien extrait ---"
reset
sonde "$OUVERT" "$TMP/conf2"
if [ "$RC" -eq 0 ] && [ "$(cat "$E" 2>/dev/null)" = "0 0" ]; then pass
else fail "REMOTE=user@127.0.0.1:/un/chemin : code $RC, état $(cat "$E" 2>/dev/null) ($OUT)"; fi

echo "--- 8. config absente : erreur, aucun état ni alerte ---"
reset
sonde "$OUVERT" "$TMP/conf_vide"
if [ "$RC" -ne 0 ]; then pass; else fail "sans remote : code 0"; fi
if [ -e "$E" ]; then fail "sans remote : état écrit"; else pass; fi
if [ "$(appels)" = "0" ]; then pass; else fail "sans remote : alerte ($(cat "$TMP/appels"))"; fi

echo
echo "verif-pugin: $PASS assertions OK, $FAIL échec(s)"
[ "$FAIL" -eq 0 ]
