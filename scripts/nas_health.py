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


# --- RAID et scrub -------------------------------------------------------------

_MD_ACTIONS = ("resync", "recovery", "reshape", "check", "repair")
# check et repair sont des scrubs : le tableau reste sain pendant leur passage.
_MD_SYNCING = ("resync", "recovery", "reshape")
_MD_HEAD = re.compile(r"^(md\d+)\s*:\s*(\S+)")
_MD_DEVICES = re.compile(r"\[(\d+)/(\d+)\]\s+\[([U_]+)\]")
_MD_ACTION = re.compile(r"\b(" + "|".join(_MD_ACTIONS) + r")\s*=\s*(\d+(?:\.\d+)?%)?")


def parse_mdstat(text: str, array: str = "md0"):
    """Bloc de `array` dans /proc/mdstat, ou None s'il est absent.

    Renvoie {"state": clean|degraded|syncing|inactive, "map", "devices": [n, m],
    "action", "progress"}. degraded l'emporte sur syncing (reconstruction d'un
    tableau dégradé).
    """
    block = None
    for line in (text or "").splitlines():
        head = _MD_HEAD.match(line)
        if block is None:
            if head and head.group(1) == array:
                block = [line]
            continue
        if not line.strip() or head:
            break
        block.append(line)
    if block is None:
        return None
    body = "\n".join(block)
    active = _MD_HEAD.match(block[0]).group(2) == "active"
    dev = _MD_DEVICES.search(body)
    act = _MD_ACTION.search(body)
    devices = [int(dev.group(1)), int(dev.group(2))] if dev else None
    umap = dev.group(3) if dev else None
    action = act.group(1) if act else None
    progress = act.group(2) if act else None
    if not active:
        state = "inactive"
    elif devices is None or devices[1] < devices[0] or "_" in umap:
        state = "degraded"
    elif action in _MD_SYNCING:
        state = "syncing"
    else:
        state = "clean"
    return {"state": state, "map": umap, "devices": devices,
            "action": action, "progress": progress}


def eval_raid(md, mismatch_cnt, now: int) -> dict:
    if md is None:
        value = {"state": "missing", "map": None, "devices": None,
                 "action": None, "progress": None, "mismatch_cnt": mismatch_cnt}
        return make_check("crit", value, "md0 absent de /proc/mdstat", now)
    value = {"state": md["state"], "map": md["map"], "devices": md["devices"],
             "action": md["action"], "progress": md["progress"],
             "mismatch_cnt": mismatch_cnt}
    statuses, notes = [], []
    if md["state"] in ("inactive", "degraded"):
        statuses.append("crit")
        notes.append(f"md0 {md['state']}")
    elif md["state"] == "syncing":
        statuses.append("warn")
        notes.append(f"{md['action']} en cours")
    else:
        statuses.append("ok")
    if md["devices"]:
        notes.append(f"[{md['devices'][0]}/{md['devices'][1]}] [{md['map']}]")
    if md["action"]:
        notes.append(f"{md['action']} {md['progress'] or ''}".strip())
    if mismatch_cnt is None:
        statuses.append("unknown")
        notes.append("mismatch_cnt illisible")
    elif mismatch_cnt > 0:
        statuses.append("warn")
        notes.append(f"mismatch_cnt {mismatch_cnt}")
    return make_check(worst(statuses), value, ", ".join(dict.fromkeys(notes)), now)


def parse_dmesg_check_done(dmesg, btime: int, array: str = "md0"):
    """Epoch de la dernière ligne « md: <array>: data-check done. », ou None.

    L'horodatage dmesg est relatif au boot ; btime vient de /proc/stat.
    """
    rx = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\]\s+md: " + re.escape(array) + r": data-check done\.",
                    re.MULTILINE)
    found = rx.findall(dmesg or "")
    if not found:
        return None
    return int(btime + float(found[-1]))


def update_scrub_memo(memo, sync_action, last_sync_action, dmesg_done, now: int) -> dict:
    """Nouveau mémo de scrub (l'argument n'est pas modifié).

    Un scrub terminé n'est retenu que si le collecteur l'a vu tourner
    (in_check) puis a observé la transition check -> idle. Une fin datée par
    dmesg plus récente que la mémoire l'emporte. sync_action None (illisible) :
    in_check inchangé.
    """
    m = {"observing_since": now, "in_check": False, "last_completed": None}
    if memo:
        m.update({k: memo[k] for k in m if k in memo})
    if sync_action is not None:
        if m["in_check"] and last_sync_action == "check" and sync_action == "idle":
            m["last_completed"] = now
        m["in_check"] = sync_action == "check"
    if dmesg_done is not None and (m["last_completed"] is None or dmesg_done > m["last_completed"]):
        m["last_completed"] = dmesg_done
    return m


def eval_scrub(memo: dict, now: int, max_days: int) -> dict:
    last = memo.get("last_completed")
    limit = max_days * 86400
    if last is None:
        since = memo.get("observing_since", now)
        days = (now - since) // 86400
        if now - since > limit:
            return make_check("warn", None, f"aucun scrub vu en {days} j d'observation", now)
        return make_check("unknown", None, f"aucun scrub vu depuis {days} j d'observation", now)
    days = (now - last) // 86400
    status = "warn" if now - last > limit else "ok"
    return make_check(status, last, f"dernier scrub il y a {days} j", now)


# --- SMART -------------------------------------------------------------------

_SMART_HEALTH = re.compile(r"SMART overall-health self-assessment test result:\s*(\S+)")
# ID ATTRIBUTE_NAME FLAG VALUE WORST THRESH TYPE UPDATED WHEN_FAILED RAW_VALUE
_SMART_ATTR = re.compile(r"^\s*(\d+)\s+\S+\s+0x[0-9a-fA-F]+\s+(?:\S+\s+){6}(\d+)", re.MULTILINE)
# Attributs comparés à la ligne de base mémorisée au premier relevé.
SMART_BASELINE_ATTRS = (5, 199)


def parse_smartctl(text):
    """Sortie de `smartctl -n standby -H -A`.

    None si vide ; {"standby": True} si le disque dort ; sinon
    {"standby": False, "health": "PASSED"|"FAILED"|None, "attrs": {id: raw}},
    raw = premier entier de la colonne RAW_VALUE (« 30 (Min/Max 20/35) » -> 30).
    """
    if not text or not text.strip():
        return None
    if "Device is in STANDBY mode" in text:
        return {"standby": True}
    health = None
    m = _SMART_HEALTH.search(text)
    if m:
        word = m.group(1).upper()
        if word.startswith("PASSED"):
            health = "PASSED"
        elif word.startswith("FAILED"):
            health = "FAILED"
    attrs = {int(i): int(raw) for i, raw in _SMART_ATTR.findall(text)}
    return {"standby": False, "health": health, "attrs": attrs}


def eval_smart(parsed, baseline, prev, now: int, stale_s: int):
    """(contrôle, nouvelle ligne de base) d'un disque.

    Disque en veille : le contrôle précédent est rendu tel quel tant qu'il a
    moins de stale_s secondes, puis unknown. Ligne de base des attributs 5 et
    199 (clés "5", "199") fixée au premier relevé, jamais relevée ensuite.
    """
    if parsed is None:
        return make_check("unknown", None, "smartctl sans sortie", now), baseline
    if parsed.get("standby"):
        if prev is not None and now - prev.get("checked_at", 0) <= stale_s:
            return prev, baseline
        return make_check("unknown", None, "en veille, aucun relevé depuis plus de "
                          f"{stale_s // 3600} h", now), baseline

    attrs = parsed["attrs"]
    new_base = dict(baseline) if baseline else {}
    for a in SMART_BASELINE_ATTRS:
        if str(a) not in new_base and a in attrs:
            new_base[str(a)] = attrs[a]
    if not new_base and baseline is None:
        new_base = None

    temp = attrs.get(194, attrs.get(190))
    value = {"health": parsed["health"], "temp": temp, "hours": attrs.get(9),
             "realloc": attrs.get(5), "pending": attrs.get(197),
             "offline_unc": attrs.get(198), "crc": attrs.get(199)}

    statuses, notes = ["ok"], []
    if parsed["health"] == "FAILED":
        statuses.append("crit")
        notes.append("verdict SMART FAILED")
    elif parsed["health"] is None:
        statuses.append("unknown")
        notes.append("verdict SMART absent")
    for key, label in (("pending", "secteurs en attente (197)"),
                       ("offline_unc", "secteurs incorrigibles (198)")):
        if value[key]:
            statuses.append("warn")
            notes.append(f"{label} : {value[key]}")
    for a, key, label in ((5, "realloc", "secteurs réalloués (5)"),
                          (199, "crc", "erreurs CRC UDMA (199)")):
        base = (new_base or {}).get(str(a))
        if value[key] is not None and base is not None and value[key] > base:
            statuses.append("warn")
            notes.append(f"{label} : {value[key]}, base {base}")
    if not notes:
        notes.append(f"{parsed['health']}, {temp} °C" if temp is not None else parsed["health"])
    return make_check(worst(statuses), value, " ; ".join(notes), now), new_base


def eval_smartd(running, now: int) -> dict:
    if running is None:
        return make_check("unknown", None, "état de smartd illisible", now)
    if running:
        return make_check("ok", True, "smartd actif", now)
    return make_check("warn", False, "smartd arrêté", now)
