#!/usr/bin/env bash
# Notification Discord. Recopie du motif de pugin.ovh
# (/srv/nix-flakes/worktree/notify.sh), dans sa version corrigee.
#
# Usage : notify.sh <info|warn|error> <message> [expediteur]
#
# Sort TOUJOURS en 0 — une notification perdue ne doit pas transformer une
# sauvegarde reussie en echec. Mais DIT sur stderr quand l'envoi echoue :
# curl -sS sans -f sort en 0 sur un 401, donc un webhook revoque passerait
# pour un envoi reussi. Defaut trouve et corrige le 2026-08-11.
set -uo pipefail

SEVERITE="${1:-info}"
MESSAGE="${2:-(message vide)}"
EXPEDITEUR="${3:-thinkpad}"
CONF="${NOTIFY_CONF:-/etc/restic/notify.conf}"

[ -r "$CONF" ] || { echo "notify: config illisible ($CONF)" >&2; exit 0; }
# shellcheck disable=SC1090
. "$CONF"
[ -n "${DISCORD_WEBHOOK:-}" ] || { echo "notify: DISCORD_WEBHOOK vide" >&2; exit 0; }

case "$SEVERITE" in
  error) COULEUR=15158332; TITRE="Échec" ;;
  warn)  COULEUR=15105570; TITRE="Alerte" ;;
  *)     COULEUR=3066993;  TITRE="Info" ;;
esac

CORPS=$(python3 - "$TITRE" "$MESSAGE" "$COULEUR" "$EXPEDITEUR" <<'PY'
import json, sys
titre, message, couleur, expediteur = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
if len(message) > 3800:
    message = message[:3800] + "\n… (tronqué)"
print(json.dumps({
    "username": expediteur,
    "embeds": [{"title": titre, "description": message, "color": couleur}],
}))
PY
)

CODE=$(curl -sS -m 15 -o /dev/null -w '%{http_code}' -X POST \
       -H "Content-Type: application/json" -d "$CORPS" "$DISCORD_WEBHOOK" 2>/dev/null) || CODE="000"
case "$CODE" in
  2*)          ;;
  000)         echo "notify: Discord injoignable" >&2 ;;
  401|403|404) echo "notify: webhook REFUSÉ (HTTP $CODE) — révoqué ?" >&2 ;;
  429)         echo "notify: débit limité (HTTP 429), message perdu" >&2 ;;
  *)           echo "notify: envoi échoué (HTTP $CODE)" >&2 ;;
esac
exit 0
