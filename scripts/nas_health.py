#!/usr/bin/env python3
"""Collecteur de santé du DNS-345.

Lancé par cron toutes les 5 min sur le NAS, il mesure RAID, scrub, SMART,
espace, systèmes de fichiers, erreurs ATA, horloge, réplication, fraîcheur des
données et sauvegarde du rootfs, puis écrit l'état de façon atomique dans
/var/lib/nas-health/state.json, que webui.py sert dans /api/status.

Le module sépare des fonctions pures (parsing de textes, évaluation d'une
mesure en contrôle) d'une couche de sondes qui fait les entrées-sorties.
Chaque contrôle a la forme
    {"status": "ok|warn|crit|unknown", "value": …, "detail": "…", "checked_at": <epoch>}
Un contrôle qui n'a pas pu s'exécuter rend « unknown », jamais « ok ».

Seuils surchargeables dans /etc/default/nas-health. Conception :
docs/superpowers/specs/2026-11-28-fiabilisation-design.md.

Bibliothèque standard seule (Python 3.11, Debian Bookworm).
"""

import re

STATE_PATH = "/var/lib/nas-health/state.json"
DEFAULTS_PATH = "/etc/default/nas-health"

STATUSES = ("ok", "warn", "crit", "unknown")
# Une mesure absente peut cacher un crit : unknown passe devant warn.
SEVERITY = {"ok": 0, "warn": 1, "unknown": 2, "crit": 3}

DEFAULTS = {
    "SPACE_WARN_PCT": 85,
    "SPACE_CRIT_PCT": 95,
    "SCRUB_MAX_DAYS": 40,
    "REPLICATION_MAX_HOURS": 36,
    "PROJECTION_MIN_DAYS": 60,
    "ROOTFS_BACKUP_MAX_DAYS": 8,
    "MIN_YEAR": 2026,
    "EXPENSIVE_PERIOD_S": 3600,
    "SMART_STALE_S": 86400,
    "SMART_DEVICES": "sda sdb sdc sdd",
    "DATA_MOUNT": "/srv/data",
    "DATA_DEVICE": "/dev/md0",
    "ROOT_DEVICE": "/dev/sda1",
}
FRESHNESS_PREFIX = "FRESHNESS_MAX_DAYS_"


# --- Socle -------------------------------------------------------------------

def worst(statuses) -> str:
    """Statut le plus grave ; une liste vide donne « unknown » (rien mesuré)."""
    result = None
    for s in statuses:
        if s not in SEVERITY:
            raise ValueError(f"statut inconnu : {s!r}")
        if result is None or SEVERITY[s] > SEVERITY[result]:
            result = s
    return "unknown" if result is None else result


def make_check(status: str, value, detail: str, now: int) -> dict:
    if status not in STATUSES:
        raise ValueError(f"statut inconnu : {status!r}")
    return {"status": status, "value": value, "detail": detail, "checked_at": int(now)}


_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def parse_defaults(text: str) -> dict:
    """Affectations KEY=VALUE d'un fichier /etc/default ; le reste est ignoré.

    Valeur entre guillemets simples ou doubles : leur contenu. Sans guillemets :
    jusqu'au premier blanc (un « # commentaire » en fin de ligne est écarté).
    """
    out = {}
    for line in (text or "").splitlines():
        m = _ASSIGN.match(line.strip())
        if not m:
            continue
        key, raw = m.group(1), m.group(2)
        if raw[:1] in ("'", '"'):
            end = raw.find(raw[0], 1)
            if end < 0:
                continue
            value = raw[1:end]
        else:
            value = raw.split(None, 1)[0] if raw.strip() else ""
        out[key] = value
    return out


def load_config(text) -> dict:
    """DEFAULTS surchargés par le texte de /etc/default/nas-health.

    Les clés dont la valeur par défaut est un entier, et les FRESHNESS_MAX_DAYS_*,
    sont converties en int ; une valeur non entière garde le défaut (ou, pour
    FRESHNESS_MAX_DAYS_*, est écartée).
    """
    cfg = dict(DEFAULTS)
    if text is None:
        return cfg
    for key, value in parse_defaults(text).items():
        if isinstance(DEFAULTS.get(key), int) or key.startswith(FRESHNESS_PREFIX):
            try:
                cfg[key] = int(value)
            except ValueError:
                continue
        else:
            cfg[key] = value
    return cfg
