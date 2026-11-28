#!/bin/sh
# Tests de la logique pure de scripts/deploy.sh et de sa table
# scripts/nas/deploy.manifest, sans NAS.
#
# deploy.sh est sourcé avec DEPLOY_LIB=1, qui l'arrête avant tout ssh et
# n'expose que read_table et build_manifest. Le contrat vérifié est celui de
# nas-health : le manifeste écrit sur le NAS doit être lisible par
# parse_manifest, sinon la dérive des fichiers installés n'est plus surveillée.

set -u
cd "$(dirname "$0")/.." || exit 1

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { echo "  [FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

TABLE=scripts/nas/deploy.manifest
[ -f scripts/deploy.sh ] || { echo "scripts/deploy.sh absent" >&2; exit 1; }
[ -f "$TABLE" ] || { echo "$TABLE absent" >&2; exit 1; }

DEPLOY_LIB=1 . ./scripts/deploy.sh || { echo "impossible de sourcer scripts/deploy.sh" >&2; exit 1; }
command -v read_table >/dev/null 2>&1 && command -v build_manifest >/dev/null 2>&1 || {
    echo "read_table() ou build_manifest() introuvable" >&2
    exit 1
}

TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT INT TERM

echo "--- 1. la table ---"
if read_table "$TABLE" > "$TMP/entries"; then pass; else fail "read_table refuse la table du dépôt"; fi
n_lines=$(grep -Evc '^[[:space:]]*(#|$)' "$TABLE")
n_entries=$(wc -l < "$TMP/entries")
if [ "$n_entries" -gt 0 ] && [ "$n_entries" -eq "$n_lines" ]; then pass
else fail "read_table : $n_entries entrée(s) pour $n_lines ligne(s) utiles"; fi

while read -r src dest mode once; do
    if git ls-files --error-unmatch "$src" >/dev/null 2>&1; then pass; else fail "$src n'est pas suivi par git"; fi
    case "$mode" in 0644|0755) pass ;; *) fail "$src : mode $mode hors {0644,0755}" ;; esac
    case "$once" in ''|once) pass ;; *) fail "$src : 4e colonne « $once »" ;; esac
    : "$dest"
done < "$TMP/entries"
dups=$(awk '{ print $2 }' "$TMP/entries" | sort | uniq -d)
if [ -z "$dups" ]; then pass; else fail "destinations en double : $dups"; fi

echo "--- 2. read_table ---"
cat > "$TMP/t_ok" <<'EOF'
# commentaire

scripts/webui.py   /usr/local/bin/nas-dashboard.py   0755
   # commentaire indenté
scripts/nas/nas-health.default /etc/default/nas-health 0644 once
EOF
got=$(read_table "$TMP/t_ok")
want=$(printf '%s\n' "scripts/webui.py /usr/local/bin/nas-dashboard.py 0755" \
                     "scripts/nas/nas-health.default /etc/default/nas-health 0644 once")
if [ "$got" = "$want" ]; then pass; else fail "read_table : obtenu [$got], attendu [$want]"; fi

printf '%s\n' "scripts/webui.py /usr/local/bin/nas-dashboard.py" > "$TMP/t_2col"
if read_table "$TMP/t_2col" >/dev/null 2>&1; then fail "ligne à 2 colonnes acceptée"; else pass; fi
printf '%s\n' "scripts/webui.py /usr/local/bin/x 0755 parfois" > "$TMP/t_4col"
if read_table "$TMP/t_4col" >/dev/null 2>&1; then fail "4e colonne autre que once acceptée"; else pass; fi
printf '%s\n' "scripts/webui.py usr/local/bin/x 0755" > "$TMP/t_rel"
if read_table "$TMP/t_rel" >/dev/null 2>&1; then fail "destination relative acceptée"; else pass; fi

# Les chemins sont interpolés entre apostrophes dans des commandes ssh.
reject() { # $1 = ligne, $2 = libellé
    printf '%s\n' "$1" > "$TMP/t_bad"
    if read_table "$TMP/t_bad" >/dev/null 2>&1; then fail "$2 accepté"; else pass; fi
}
reject "scripts/we'bui.py /usr/local/bin/x 0755" "apostrophe dans la source"
reject "scripts/webui.py /usr/local/bin/x' 0755" "apostrophe dans la destination"
reject 'scripts/$webui.py /usr/local/bin/x 0755' "\$ dans la source"
reject 'scripts/webui.py /usr/local/bin/$(x) 0755' "\$ dans la destination"
reject "scripts/webui.py /usr/local/bin/x 755" "mode 755 sans zéro initial"
reject "scripts/webui.py /usr/local/bin/x 0999" "mode 0999"

echo "--- 3. build_manifest ---"
if build_manifest "$TABLE" > "$TMP/manifest"; then pass; else fail "build_manifest a échoué"; fi
if sed -n 1p "$TMP/manifest" | grep -Eq '^commit [0-9a-f]{40}$'; then pass; else fail "1re ligne : $(sed -n 1p "$TMP/manifest")"; fi
if sed -n 2p "$TMP/manifest" | grep -Eq '^dirty [01]$'; then pass; else fail "2e ligne : $(sed -n 2p "$TMP/manifest")"; fi
n_once=$(awk '$4 == "once"' "$TMP/entries" | wc -l)
n_man=$(wc -l < "$TMP/manifest")
if [ "$n_man" -eq $((2 + n_entries - n_once)) ]; then pass
else fail "manifeste : $n_man lignes, attendu $((2 + n_entries - n_once))"; fi
while read -r src dest mode once; do
    sum=$(sha256sum "$src" | cut -c1-64)
    if [ "$once" = "once" ]; then
        if grep -q "  $dest\$" "$TMP/manifest"; then fail "entrée once $dest dans le manifeste"; else pass; fi
    elif grep -qx "$sum  $dest" "$TMP/manifest"; then pass
    else fail "$dest : sha256 de $src absent du manifeste"; fi
    : "$mode"
done < "$TMP/entries"

echo "--- 3b. dirty dans un dépôt temporaire ---"
REPO="$TMP/repo"
mkdir -p "$REPO/scripts"
echo "a" > "$REPO/scripts/f.sh"
echo "scripts/f.sh /usr/local/bin/f.sh 0755" > "$REPO/table"
( cd "$REPO" && git init -q && git add . \
  && git -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false commit -qm init ) \
  || fail "dépôt temporaire impossible à créer"
got=$(cd "$REPO" && build_manifest table | sed -n 2p)
if [ "$got" = "dirty 0" ]; then pass; else fail "dépôt propre : $got"; fi
echo "b" > "$REPO/scripts/f.sh"
got=$(cd "$REPO" && build_manifest table | sed -n 2p)
if [ "$got" = "dirty 1" ]; then pass; else fail "dépôt modifié : $got"; fi

echo "--- 4. contrat parse_manifest ---"
got=$(python3 -B -c '
import sys; sys.path.insert(0, "scripts"); import nas_health
m = nas_health.parse_manifest(open(sys.argv[1], encoding="utf-8").read())
if m is None:
    print("None")
else:
    print("nas-health" if "/usr/local/sbin/nas-health" in m["files"] else "sans-nas-health",
          "default" if "/etc/default/nas-health" in m["files"] else "sans-default")
' "$TMP/manifest")
if [ "$got" = "nas-health sans-default" ]; then pass; else fail "parse_manifest : $got"; fi

echo "--- 5. remote_state : trois états ---"
command -v remote_state >/dev/null 2>&1 || fail "remote_state() introuvable"
HOST=test@example.invalid
rssh() { return 0; }
got=$(remote_state /etc/x 2>/dev/null); rc=$?
if [ "$rc" -eq 0 ] && [ "$got" = "present" ]; then pass; else fail "test -e 0 : [$got] rc $rc"; fi
rssh() { return 1; }
got=$(remote_state /etc/x 2>/dev/null); rc=$?
if [ "$rc" -eq 0 ] && [ "$got" = "absent" ]; then pass; else fail "test -e 1 : [$got] rc $rc"; fi
rssh() { return 255; }
got=$(remote_state /etc/x 2>/dev/null); rc=$?
if [ "$rc" -ne 0 ] && [ "$got" != "absent" ]; then pass; else fail "ssh 255 lu comme [$got] rc $rc"; fi

echo "--- 6. push_file : transfert vérifié ---"
command -v push_file >/dev/null 2>&1 || fail "push_file() introuvable"
printf 'ligne %s\n' 1 2 3 4 5 6 7 8 9 > "$TMP/src"
rssh() { sh -c "$*"; }                       # « NAS » local
if push_file "$TMP/src" "$TMP/nas/etc/ok" 0644 >/dev/null 2>&1 && cmp -s "$TMP/src" "$TMP/nas/etc/ok"; then
    pass
else fail "transfert complet non installé"; fi
m=$(stat -c %a "$TMP/nas/etc/ok" 2>/dev/null)
if [ "$m" = "644" ]; then pass; else fail "mode installé : $m"; fi
rssh() { head -c 10 | sh -c "$*"; }          # ssh coupé : EOF après 10 octets
if push_file "$TMP/src" "$TMP/nas/etc/trunc" 0644 >/dev/null 2>&1; then
    fail "transfert tronqué déclaré réussi"
else pass; fi
if [ -e "$TMP/nas/etc/trunc" ]; then fail "fichier tronqué installé"; else pass; fi
if [ -e "$TMP/nas/etc/trunc.deploy-tmp" ]; then fail ".deploy-tmp laissé"; else pass; fi
echo "ancien" > "$TMP/nas/etc/ok"
if push_file "$TMP/src" "$TMP/nas/etc/ok" 0644 >/dev/null 2>&1; then fail "tronqué sur existant : réussi"; else pass; fi
if [ "$(cat "$TMP/nas/etc/ok")" = "ancien" ]; then pass; else fail "fichier existant écrasé par un transfert tronqué"; fi

echo "--- 7. daemon_restarts ---"
# Imprime exactement les commandes de relance, une par ligne, que deploy.sh
# exécute ensuite sur le NAS (décision de Mae : relance automatique).
command -v daemon_restarts >/dev/null 2>&1 || fail "daemon_restarts() introuvable"
got=$(daemon_restarts /usr/local/sbin/nas-health /etc/cron.d/nas-health)
if [ -z "$got" ]; then pass; else fail "aucun démon touché : [$got]"; fi
got=$(daemon_restarts /etc/default/fan-control)
if [ "$got" = "service fan-control restart" ]; then pass; else fail "fan-control : [$got]"; fi
# Script init changé (ou nouveau) : systemd doit relire ses unités générées
# avant la relance, sinon « service » ne connaît pas encore fan-control.
got=$(daemon_restarts /usr/local/bin/fan-control.sh /etc/init.d/fan-control /etc/default/fan-control)
want=$(printf '%s\n%s' "systemctl daemon-reload" "service fan-control restart")
if [ "$got" = "$want" ]; then pass; else fail "trois fichiers fan-control, une relance : [$got]"; fi
got=$(daemon_restarts /etc/smartd.conf)
if [ "$got" = "service smartmontools reload" ]; then pass; else fail "smartd : [$got]"; fi
got=$(daemon_restarts /etc/init.d/fan-control /etc/smartd.conf)
want=$(printf '%s\n%s\n%s' "systemctl daemon-reload" "service fan-control restart" "service smartmontools reload")
if [ "$got" = "$want" ]; then pass; else fail "deux démons : [$got]"; fi
got=$(daemon_restarts)
if [ -z "$got" ]; then pass; else fail "sans argument : [$got]"; fi

echo
echo "deploy: $PASS assertions OK, $FAIL échec(s)"
[ "$FAIL" -eq 0 ]
