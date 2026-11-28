#!/bin/sh
# Déploie sur le NAS les fichiers listés dans scripts/nas/deploy.manifest et y
# écrit le manifeste lu par nas-health (contrôle de dérive).
#
# Usage, depuis n'importe où dans le dépôt :
#   sh scripts/deploy.sh [--dry-run] [--rebaseline-smart] [user@host]
# Hôte par défaut : root@192.168.1.27.
#
#   --dry-run           affiche les différences et le manifeste qui serait
#                       écrit ; aucune écriture sur le NAS.
#   --rebaseline-smart  lance « nas-health --rebaseline-smart » au lieu de
#                       « nas-health --force » (après remplacement d'un disque).
#
# Préalables vérifiés avant toute écriture (refus, code 1) :
#   /etc/restic-replication/remote lisible (cible de repliquer-pugin, non suivie),
#   nice, ionice, flock et python3 présents.
#
# Sans --dry-run : chaque destination qui diffère est copiée dans
# /root/backup-deploy/<horodatage>/ avant d'être remplacée par dest.deploy-tmp
# puis mv (atomique). Les entrées « once » ne remplacent jamais un fichier
# présent. Relancé sans changement, ne crée aucune sauvegarde et ne modifie
# aucun fichier.
# Si un fichier de fan-control ou /etc/smartd.conf a changé, le service est
# relancé (fan-control restart, smartmontools reload) ; un échec arrête tout.

TABLE=scripts/nas/deploy.manifest
MANIFEST_DEST=/var/lib/nas-health/manifest
REMOTE_CONF=/etc/restic-replication/remote

# read_table <fichier> : imprime les entrées valides « src dest mode [once] »,
# séparées par une espace ; commentaires et lignes vides ignorés. Code 1 (avec
# un message sur stderr) si une ligne est mal formée. Les chemins n'admettent
# que [A-Za-z0-9._/-] : ils sont ensuite interpolés dans des commandes ssh.
read_table() {
    awk '
        /^[[:space:]]*(#|$)/ { next }
        {
            ok = (NF == 3 || (NF == 4 && $4 == "once")) \
                 && $1 ~ /^[A-Za-z0-9._][A-Za-z0-9._\/-]*$/ \
                 && $2 ~ /^\/[A-Za-z0-9._\/-]+$/ \
                 && $3 ~ /^0[0-7][0-7][0-7]$/
            if (!ok) {
                printf "deploy: %s, ligne %d invalide : %s\n", FILENAME, NR, $0 > "/dev/stderr"
                bad = 1
                next
            }
            print $1, $2, $3 (NF == 4 ? " once" : "")
        }
        END { exit bad }
    ' "$1"
}

# build_manifest <fichier_table> : manifeste au format de parse_manifest
# (scripts/nas_health.py) : « commit <sha> », « dirty 0|1 », puis
# « <sha256>  <dest> » par entrée, sauf les entrées « once ».
build_manifest() {
    _bm_entries=$(read_table "$1") || return 1
    _bm_commit=$(git rev-parse HEAD) || return 1
    if git diff --quiet HEAD --; then _bm_dirty=0; else _bm_dirty=1; fi
    printf 'commit %s\ndirty %s\n' "$_bm_commit" "$_bm_dirty"
    printf '%s\n' "$_bm_entries" | while read -r _bm_src _bm_dest _bm_mode _bm_once; do
        [ -z "$_bm_once" ] || continue
        [ -f "$_bm_src" ] || { echo "deploy: source absente : $_bm_src" >&2; exit 1; }
        _bm_sum=$(sha256sum < "$_bm_src") || exit 1
        printf '%s  %s\n' "${_bm_sum%% *}" "$_bm_dest"
        : "$_bm_mode"
    done
}

rssh() { # commande distante ; stdin à rediriger explicitement par l'appelant
    ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" "$@"
}

# remote_state <dest> : imprime « present » ou « absent ». Code 1, sans rien
# imprimer, si ssh échoue (code 255 : connexion ratée) : une erreur ne doit
# jamais passer pour une absence, qui ferait écraser le fichier sans sauvegarde.
remote_state() {
    rssh "test -e '$1'" </dev/null && _rs=0 || _rs=$?
    case "$_rs" in
        0) echo present ;;
        1) echo absent ;;
        *) echo "deploy: état de $1 illisible sur $HOST (code $_rs)" >&2; return 1 ;;
    esac
}

# push_file <fichier_local> <dest> <mode> : copie en dest.deploy-tmp, vérifie
# son sha256 côté NAS, puis chmod et mv (atomique). « cat > T » sort en 0 sur
# un EOF prématuré (ssh coupé) : sans le contrôle, mv installerait un fichier
# tronqué. En cas d'échec, T est supprimé et dest reste intact.
push_file() {
    _pf_sum=$(sha256sum < "$1") || return 1
    _pf_sum=${_pf_sum%% *}
    _pf_tmp="$2.deploy-tmp"
    rssh "mkdir -p '$(dirname "$2")' && cat > '$_pf_tmp' \
          && printf '%s  %s\n' '$_pf_sum' '$_pf_tmp' | sha256sum -c --quiet \
          && chmod $3 '$_pf_tmp' && mv '$_pf_tmp' '$2' \
          || { rm -f '$_pf_tmp'; exit 1; }" < "$1"
}

# daemon_restarts <dest>... : imprime, une par ligne, la commande qui fait
# relire ses fichiers au démon concerné (relance automatique, décision de Mae).
# Une seule relance par démon, quel que soit le nombre de fichiers changés.
# Le service de smartd s'appelle smartmontools sous Debian (voir README).
daemon_restarts() {
    _dr_fan=0
    _dr_smart=0
    _dr_init=0
    for _dr in "$@"; do
        case "$_dr" in
            /etc/init.d/fan-control) _dr_fan=1; _dr_init=1 ;;
            /usr/local/bin/fan-control.sh|/etc/default/fan-control) _dr_fan=1 ;;
            /etc/smartd.conf) _dr_smart=1 ;;
        esac
    done
    # Le NAS tourne sous systemd : un script init nouveau ou modifié n'est vu
    # qu'après regénération des unités (sinon « unité inconnue »).
    [ "$_dr_init" = 0 ] || echo "systemctl daemon-reload"
    [ "$_dr_fan" = 0 ] || echo "service fan-control restart"
    [ "$_dr_smart" = 0 ] || echo "service smartmontools reload"
    return 0
}

# show_diffs <entrées> : pour chaque entrée, diff -u entre la destination sur
# le NAS et le fichier local, « nouveau » si absente. Lecture seule.
show_diffs() {
    while read -r _sd_src _sd_dest _sd_mode _sd_once <&3; do
        _sd_st=$(remote_state "$_sd_dest") || return 1
        if [ "$_sd_st" = absent ]; then
            echo "== $_sd_dest : nouveau (depuis $_sd_src, mode $_sd_mode)"
            continue
        fi
        if [ -n "$_sd_once" ]; then
            echo "== $_sd_dest : présent, entrée once, laissé tel quel"
            continue
        fi
        _sd_rmode=$(rssh "stat -c %a '$_sd_dest'" </dev/null)
        if rssh "cat '$_sd_dest'" </dev/null \
            | diff -u --label "$HOST:$_sd_dest" --label "$_sd_src" - "$_sd_src"; then
            _sd_state="identique"
        else
            _sd_state="diffère (ci-dessus)"
        fi
        [ "$_sd_rmode" = "${_sd_mode#0}" ] || _sd_state="$_sd_state, mode $_sd_rmode -> $_sd_mode"
        echo "== $_sd_dest : $_sd_state"
    done 3<<EOF
$1
EOF
}

# Sourcé par les tests unitaires : on s'arrête ici, avant tout ssh.
if [ "${DEPLOY_LIB:-0}" = "1" ]; then
    return 0 2>/dev/null || exit 0
fi

set -eu

# die : en plus du message, rappelle les relances que les fichiers déjà
# installés demandent encore. Sinon une exécution interrompue les perdrait :
# à la suivante, ces fichiers sont « identiques » et rien n'est relancé.
die() {
    echo "deploy: $*" >&2
    # shellcheck disable=SC2086  # liste de chemins sans espace (read_table)
    _die_pend=$(daemon_restarts ${CHANGED:-})
    [ -z "$_die_pend" ] || printf 'deploy: relances à faire à la main sur le NAS :\n%s\n' "$_die_pend" >&2
    exit 1
}

DRY=0
NH_ARG=--force
HOST=root@192.168.1.27
for a in "$@"; do
    case "$a" in
        --dry-run) DRY=1 ;;
        --rebaseline-smart) NH_ARG=--rebaseline-smart ;;
        -*) die "option inconnue : $a" ;;
        *) HOST=$a ;;
    esac
done

cd "$(dirname "$0")/.."

ENTRIES=$(read_table "$TABLE") || die "table $TABLE invalide"
MANIFEST=$(build_manifest "$TABLE") || die "manifeste impossible à construire"

# --------------------------------------------------------------- préalables
rssh true </dev/null || die "$HOST injoignable"
rssh "test -r $REMOTE_CONF" </dev/null \
    || die "préalable : $REMOTE_CONF absent sur $HOST (REMOTE=<compte>@<hôte>:, 0600 root) — sans lui repliquer-pugin échoue"
for tool in nice ionice flock python3; do
    rssh "command -v $tool >/dev/null" </dev/null || die "préalable : $tool absent sur $HOST"
done

# ------------------------------------------------------------------ dry-run
if [ "$DRY" -eq 1 ]; then
    show_diffs "$ENTRIES" || die "lecture du NAS interrompue"
    echo "== manifeste qui serait écrit dans $MANIFEST_DEST :"
    printf '%s\n' "$MANIFEST"
    exit 0
fi

# -------------------------------------------------------------- déploiement
BACKUP="/root/backup-deploy/$(date +%Y%m%d-%H%M%S)"
changed=0
CHANGED=""
while read -r src dest mode once <&3; do
    state=$(remote_state "$dest") || die "arrêt : état de $dest inconnu"
    if [ "$state" = present ]; then
        if [ -n "$once" ]; then
            echo "= $dest : présent, entrée once, laissé tel quel"
            continue
        fi
        lsum=$(sha256sum < "$src"); lsum=${lsum%% *}
        rsum=$(rssh "sha256sum < '$dest'" </dev/null) || rsum=""
        rsum=${rsum%% *}
        [ -n "$rsum" ] || die "sha256 de $dest illisible sur $HOST"
        rmode=$(rssh "stat -c %a '$dest'" </dev/null)
        if [ "$lsum" = "$rsum" ] && [ "$rmode" = "${mode#0}" ]; then
            echo "= $dest : identique"
            continue
        fi
        rssh "mkdir -p '$BACKUP$(dirname "$dest")' && cp -p '$dest' '$BACKUP$dest'" </dev/null \
            || die "sauvegarde de $dest impossible"
        echo "~ $dest : remplacé (ancien dans $BACKUP$dest)"
    else
        echo "+ $dest : nouveau"
    fi
    push_file "$src" "$dest" "$mode" || die "écriture de $dest impossible (transfert vérifié en échec)"
    changed=$((changed + 1))
    CHANGED="$CHANGED $dest"
done 3<<EOF
$ENTRIES
EOF

current=$(rssh "cat $MANIFEST_DEST 2>/dev/null" </dev/null || true)
if [ "$current" = "$MANIFEST" ]; then
    echo "= $MANIFEST_DEST : identique"
else
    MANIFEST_TMP=$(mktemp)
    printf '%s\n' "$MANIFEST" > "$MANIFEST_TMP"
    push_file "$MANIFEST_TMP" "$MANIFEST_DEST" 0644 \
        || { rm -f "$MANIFEST_TMP"; die "écriture du manifeste impossible"; }
    rm -f "$MANIFEST_TMP"
    echo "~ $MANIFEST_DEST : écrit"
fi
echo "$changed fichier(s) installé(s)"
# shellcheck disable=SC2086  # liste de chemins sans espace (read_table)
RESTARTS=$(daemon_restarts $CHANGED)
# Un démon qui ne repart pas (ventilateur !) arrête le déploiement, bruyamment.
while IFS= read -r cmd; do
    [ -n "$cmd" ] || continue
    echo "relance : $cmd"
    rssh "$cmd" </dev/null || die "« $cmd » en échec sur $HOST : vérifier le service à la main"
done <<EOF
$RESTARTS
EOF

rssh "service nas-dashboard restart" </dev/null || die "redémarrage de nas-dashboard en échec"
# Même verrou que la ligne cron : pas deux collectes concurrentes sur l'état.
rssh "flock /run/nas-health.lock nas-health $NH_ARG" </dev/null || die "nas-health $NH_ARG en échec"

# Le tableau de bord met un instant à rouvrir son port.
health_status() {
    rssh python3 - <<'PY'
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8080/api/status", timeout=10) as r:
    print(json.load(r)["health"]["status"])
PY
}
status=""
for _ in 1 2 3 4 5; do
    status=$(health_status 2>/dev/null) && break
    sleep 2
done
[ -n "$status" ] || die "/api/status illisible après le redémarrage"
echo "health.status : $status"
