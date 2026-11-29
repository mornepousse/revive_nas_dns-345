#!/bin/sh
# Tests de check_service() de test/run_tests.sh (section 6, services), sans NAS.
#
# run_tests.sh est sourcé avec RUN_TESTS_LIB=1, qui l'arrête après la
# définition de ses fonctions, avant toute sonde matérielle. La commande
# `service` est remplacée par une fonction factice : chaque cas tourne dans son
# propre processus bash, aucun état partagé.
#
# Contexte : la section 6 appelait systemctl alors que le NAS est sous sysvinit.
# systemctl introuvable -> ni PASS ni FAIL : un sshd ou un smbd arrêté passait
# inaperçu. Un service non vérifiable doit être un FAIL, jamais un silence.

set -u
cd "$(dirname "$0")/.." || exit 1

PASS=0
FAIL=0

# Garde-fou : sans RUN_TESTS_LIB, sourcer run_tests.sh lancerait toute la
# recette matérielle sur l'hôte. On ne source qu'une fois le garde présent.
if ! grep -q 'RUN_TESTS_LIB' test/run_tests.sh; then
    echo "unit_recette: test/run_tests.sh n'a pas de garde RUN_TESTS_LIB — non sourcé" >&2
    exit 1
fi

# $1 = libellé, $2 = corps de la fonction service factice, $3 = service vérifié,
# $4 = motif attendu dans la sortie (grep -E)
expect() {
    out="$(bash -c '
        RUN_TESTS_LIB=1 . ./test/run_tests.sh || { echo "SOURCE_KO"; exit 1; }
        command -v check_service >/dev/null 2>&1 || { echo "check_service absente"; exit 1; }
        service() { '"$2"'; }
        check_service "$1"
        echo "compteurs PASS=$PASS FAIL=$FAIL"
    ' _ "$3" 2>&1)"
    if printf '%s\n' "$out" | grep -Eq "$4"; then
        PASS=$((PASS + 1))
    else
        echo "  [FAIL] $1 — attendu /$4/, obtenu :" >&2
        printf '%s\n' "$out" | sed 's/^/      /' >&2
        FAIL=$((FAIL + 1))
    fi
}

expect "service en marche -> PASS" \
    'echo "sshd is running."; return 0' ssh \
    'compteurs PASS=1 FAIL=0'
expect "service arrêté (LSB 3) -> FAIL" \
    'echo "smbd is not running."; return 3' smbd \
    'compteurs PASS=0 FAIL=1'
expect "script d init absent (LSB 4) -> FAIL, pas de silence" \
    'echo "unrecognized service" >&2; return 1' smbd \
    'compteurs PASS=0 FAIL=1'
expect "le FAIL nomme le service et le code retour" \
    'return 3' smbd \
    '\[FAIL\] smbd.*rc=3'
expect "service interrogé par son nom d init, avec status" \
    '[ "$1 $2" = "ssh status" ] && return 0; return 4' ssh \
    'compteurs PASS=1 FAIL=0'
# La liste des services est vérifiée sur le texte du script : elle ne doit plus
# appeler systemctl ni interroger « sshd » (inexistant dans /etc/init.d).
if grep -Eq '^[^#]*systemctl' test/run_tests.sh; then
    echo "  [FAIL] test/run_tests.sh appelle encore systemctl (NAS sous sysvinit)" >&2
    FAIL=$((FAIL + 1))
else
    PASS=$((PASS + 1))
fi
if grep -Eq '^for SVC in .*\bsshd\b' test/run_tests.sh; then
    echo "  [FAIL] section 6 interroge sshd ; le script d'init Debian est ssh" >&2
    FAIL=$((FAIL + 1))
else
    PASS=$((PASS + 1))
fi

if [ "$FAIL" -ne 0 ]; then
    echo "unit_recette: $FAIL échec(s), $PASS réussite(s)" >&2
    exit 1
fi
echo "unit_recette: $PASS tests OK"
