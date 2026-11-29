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

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import zlib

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
    "SNAPSHOTS_DIR": "/srv/data/pugin/instantanes",
    "SNAPSHOTS_MAX_HOURS": 48,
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


def _dmesg_last_md_event(dmesg, btime: int, array: str, event: str):
    rx = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\]\s+md: " + re.escape(array)
                    + r": data-check " + event + r"\.", re.MULTILINE)
    found = rx.findall(dmesg or "")
    if not found:
        return None
    return int(btime + float(found[-1]))


def parse_dmesg_check_done(dmesg, btime: int, array: str = "md0"):
    """Epoch de la dernière ligne « md: <array>: data-check done. », ou None.

    L'horodatage dmesg est relatif au boot ; btime vient de /proc/stat.
    """
    return _dmesg_last_md_event(dmesg, btime, array, "done")


def parse_dmesg_check_interrupted(dmesg, btime: int, array: str = "md0"):
    """Epoch de la dernière ligne « md: <array>: data-check interrupted. », ou None."""
    return _dmesg_last_md_event(dmesg, btime, array, "interrupted")


# Tolérance avant de tenir un horodatage pour « dans le futur » (horloge qui saute).
FUTURE_TOLERANCE_S = 60


def _is_epoch(x) -> bool:
    """Un entier, pas un booléen (bool est une sous-classe d'int)."""
    return isinstance(x, int) and not isinstance(x, bool)


def _past_epoch(x, now: int):
    """x s'il est un entier pas plus de FUTURE_TOLERANCE_S après now, sinon None."""
    return x if _is_epoch(x) and x <= now + FUTURE_TOLERANCE_S else None


def update_scrub_memo(memo, sync_action, last_sync_action, dmesg_done, now: int,
                      dmesg_interrupted=None) -> dict:
    """Nouveau mémo de scrub (l'argument n'est pas modifié).

    `sync_action` = sysfs `md/sync_action` lu à ce passage ;
    `last_sync_action` = sysfs `md/last_sync_action`, `none` après un boot.
    Un scrub terminé n'est retenu que si le collecteur l'a vu tourner
    (in_check) puis a observé la transition check -> idle, et que dmesg ne
    montre pas d'interruption plus récente que le dernier « done ». Une fin
    datée par dmesg plus récente que la mémoire l'emporte. sync_action None
    (illisible) : in_check inchangé.

    Mémo mal typé (state.json abîmé) : chaque champ invalide reprend sa valeur
    par défaut. Un horodatage à plus de FUTURE_TOLERANCE_S dans le futur est
    ignoré.
    """
    memo = memo if isinstance(memo, dict) else {}
    since = memo.get("observing_since")
    m = {"observing_since": since if _is_epoch(since) else now,
         "in_check": memo.get("in_check") is True,
         "last_completed": _past_epoch(memo.get("last_completed"), now)}
    dmesg_done = _past_epoch(dmesg_done, now)
    dmesg_interrupted = _past_epoch(dmesg_interrupted, now)
    if sync_action is not None:
        if m["in_check"] and last_sync_action == "check" and sync_action == "idle":
            interrupted = dmesg_interrupted is not None and (
                dmesg_done is None or dmesg_interrupted > dmesg_done)
            if not interrupted:
                m["last_completed"] = now
        m["in_check"] = sync_action == "check"
    if dmesg_done is not None and (m["last_completed"] is None or dmesg_done > m["last_completed"]):
        m["last_completed"] = dmesg_done
    return m


def eval_scrub(memo: dict, now: int, max_days: int) -> dict:
    last = _past_epoch(memo.get("last_completed"), now)
    limit = max_days * 86400
    if last is None:
        since = memo.get("observing_since")
        since = since if _is_epoch(since) else now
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
_SMART_STANDBY = re.compile(r"Device is in (SLEEP|STANDBY\w*) mode")
REBASELINE_HINT = ("valeur sous la ligne de base (disque remplacé ?) : "
                   "lancer nas-health --rebaseline-smart")


def parse_smartctl(text):
    """Sortie de `smartctl -n standby -H -A`.

    None si vide ; {"standby": True} si le disque dort ; sinon
    {"standby": False, "health": "PASSED"|"FAILED"|None, "attrs": {id: raw}},
    raw = premier entier de la colonne RAW_VALUE (« 30 (Min/Max 20/35) » -> 30).
    """
    if not text or not text.strip():
        return None
    if _SMART_STANDBY.search(text):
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
    au plus stale_s secondes (un checked_at non entier ou dans le futur le
    rend périmé), puis unknown. Ligne de base des attributs 5 et 199 (clés
    "5", "199") fixée au premier relevé, jamais modifiée ensuite ; une valeur
    de base non entière est traitée comme absente.
    """
    if parsed is None:
        return make_check("unknown", None, "smartctl sans sortie", now), baseline
    if parsed.get("standby"):
        checked = prev.get("checked_at") if isinstance(prev, dict) else None
        if _past_epoch(checked, now) is not None and now - checked <= stale_s:
            return prev, baseline
        return make_check("unknown", None, "en veille, aucun relevé depuis plus de "
                          f"{stale_s // 3600} h", now), baseline

    attrs = parsed["attrs"]
    temp = attrs.get(194, attrs.get(190))
    value = {"health": parsed["health"], "temp": temp, "hours": attrs.get(9),
             "realloc": attrs.get(5), "pending": attrs.get(197),
             "offline_unc": attrs.get(198), "crc": attrs.get(199)}

    statuses, notes = [], []
    if parsed["health"] == "FAILED":
        statuses.append("crit")
        notes.append("verdict SMART FAILED")
    elif parsed["health"] is None:
        statuses.append("unknown")
        notes.append("verdict SMART absent")
    else:
        statuses.append("ok")
    if not attrs:
        statuses.append("unknown")
        notes.append("table d'attributs SMART absente")
        return make_check(worst(statuses), value, " ; ".join(notes), now), baseline

    old = baseline if isinstance(baseline, dict) else {}
    new_base = {k: v for k, v in old.items() if _is_epoch(v)}
    for a in SMART_BASELINE_ATTRS:
        if str(a) not in new_base and a in attrs:
            new_base[str(a)] = attrs[a]
    if not new_base and baseline is None:
        new_base = None

    for key, label in (("pending", "secteurs en attente (197)"),
                       ("offline_unc", "secteurs incorrigibles (198)")):
        if value[key]:
            statuses.append("warn")
            notes.append(f"{label} : {value[key]}")
    for a, key, label in ((5, "realloc", "secteurs réalloués (5)"),
                          (199, "crc", "erreurs CRC UDMA (199)")):
        base = (new_base or {}).get(str(a))
        if value[key] is None or base is None:
            continue
        if value[key] > base:
            statuses.append("warn")
            notes.append(f"{label} : {value[key]}, base {base}")
        elif value[key] < base:
            statuses.append("warn")
            notes.append(f"{label} : {value[key]} < base {base}, {REBASELINE_HINT}")
    if not notes:
        notes.append(f"{parsed['health']}, {temp} °C" if temp is not None else parsed["health"])
    return make_check(worst(statuses), value, " ; ".join(notes), now), new_base


def eval_smartd(running, now: int) -> dict:
    if running is None:
        return make_check("unknown", None, "état de smartd illisible", now)
    if running:
        return make_check("ok", True, "smartd actif", now)
    return make_check("warn", False, "smartd arrêté", now)


# --- Espace, systèmes de fichiers, ATA, horloge, notify ---------------------------

def _unescape_mount(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def parse_mounts(text: str) -> dict:
    """/proc/mounts -> {point: {"device", "fstype", "options": [...]}} ; le
    dernier montage d'un point l'emporte (montage superposé)."""
    out = {}
    for line in (text or "").splitlines():
        f = line.split()
        if len(f) < 4:
            continue
        out[_unescape_mount(f[1])] = {"device": _unescape_mount(f[0]), "fstype": f[2],
                                      "options": f[3].split(",")}
    return out


def eval_space(mount: str, mounts, st, warn: int, crit: int, now: int) -> dict:
    """Pourcentage utilisé comme df : ceil(used * 100 / (used + avail)).

    Un point non monté donne unknown : statvfs mesurerait le système de
    fichiers parent.
    """
    if mounts is None:
        return make_check("unknown", None, "/proc/mounts illisible", now)
    if mount not in mounts:
        return make_check("unknown", None, "non monté", now)
    if st is None:
        return make_check("unknown", None, "statvfs impossible", now)
    used = st.f_blocks - st.f_bfree
    if used + st.f_bavail <= 0:
        return make_check("unknown", None, "taille nulle", now)
    pct = math.ceil(used * 100 / (used + st.f_bavail))
    value = {"pct": pct, "total": st.f_blocks * st.f_frsize, "avail": st.f_bavail * st.f_frsize}
    status = "crit" if pct >= crit else "warn" if pct >= warn else "ok"
    return make_check(status, value, f"{pct} % utilisés", now)


def parse_tune2fs_errors(text):
    """« FS Error count » de `tune2fs -l` ; 0 si la ligne manque d'une sortie
    valide, None si la sortie n'est pas un listing de superbloc."""
    if not text or "Filesystem magic number:" not in text:
        return None
    m = re.search(r"^FS Error count:\s*(\d+)", text, re.MULTILINE)
    return int(m.group(1)) if m else 0


def eval_filesystems(mounts, errors: dict, required: list, now: int) -> dict:
    # « / » est toujours monté : s'il manque, la lecture de /proc/mounts a échoué.
    if mounts is None or "/" not in mounts:
        return make_check("unknown", None, "/proc/mounts illisible", now)
    if not required:
        return make_check("unknown", None, "aucun montage à contrôler", now)
    statuses, notes, value = [], [], {}
    for point in list(dict.fromkeys(list(required) + list(errors))):
        n = errors.get(point)
        info = mounts.get(point)
        if info is None:
            value[point] = None
            if point in required:
                statuses.append("crit")
                notes.append(f"{point} non monté")
            continue
        ro = "ro" in info["options"]
        value[point] = {"device": info["device"], "ro": ro, "errors": n}
        statuses.append("ok")
        if ro:
            statuses.append("crit")
            notes.append(f"{point} en lecture seule")
        if n is None:
            statuses.append("unknown")
            notes.append(f"{point} : compteur d'erreurs illisible")
        elif n > 0:
            statuses.append("warn")
            notes.append(f"{point} : {n} erreur(s) ext4")
    return make_check(worst(statuses), value, " ; ".join(notes) or "montés rw, sans erreur", now)


_ATA_ERROR = re.compile(r"\bata\d+(?:\.\d+)?: exception Emask|\bI/O error, dev \w+")


def count_ata_errors(dmesg):
    """Lignes d'erreur ATA ou d'E/S bloc du noyau ; None si dmesg illisible ou vide."""
    if dmesg is None or not dmesg.strip():
        return None
    return sum(1 for line in dmesg.splitlines() if _ATA_ERROR.search(line))


def eval_ata(n, now: int) -> dict:
    if n is None:
        return make_check("unknown", None, "dmesg illisible", now)
    if n > 0:
        return make_check("warn", n, f"{n} erreur(s) ATA/E-S depuis le boot", now)
    return make_check("ok", 0, "aucune erreur ATA depuis le boot", now)


def eval_clock(now: int, ntp_running, min_year: int) -> dict:
    year = time.gmtime(now).tm_year
    value = {"year": year, "ntp": ntp_running}
    if year < min_year:
        return make_check("crit", value, f"année {year} < {min_year}", now)
    if ntp_running is None:
        return make_check("unknown", value, "état NTP illisible", now)
    if not ntp_running:
        return make_check("warn", value, "NTP arrêté", now)
    return make_check("ok", value, "heure plausible, NTP actif", now)


def parse_notify_conf(text) -> bool:
    """Vrai si notify.conf définit un DISCORD_WEBHOOK non vide."""
    return bool(parse_defaults(text or "").get("DISCORD_WEBHOOK"))


def eval_notify(text, now: int) -> dict:
    # La valeur du webhook n'est jamais recopiée dans l'état servi.
    if parse_notify_conf(text):
        return make_check("ok", True, "webhook configuré", now)
    return make_check("warn", False, "webhook absent : notify.sh n'enverra rien", now)


# --- Réplication ---------------------------------------------------------------

_SIZE = re.compile(r"^(\d+(?:\.\d+)?)([KMGTP]?)$")
_SIZE_UNITS = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5}
# Heure locale, comme l'écrit `date '+%F %T'` dans repliquer-pugin.
_REPL_OK = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) depot restic de pugin\.ovh "
                      r"replique : (\d+) instantanes, (\S+)$")


def parse_human_size(s: str) -> int:
    """Taille au format `du -sh` (puissances de 1024) -> octets ; ValueError sinon."""
    m = _SIZE.match((s or "").strip())
    if not m:
        raise ValueError(f"taille illisible : {s!r}")
    return int(float(m.group(1)) * 1024 ** _SIZE_UNITS[m.group(2)])


def _local_epoch(stamp: str) -> int:
    return int(time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S")))


def parse_replication_log(text):
    """Lignes de succès du journal -> [(epoch, instantanés, octets)], dans
    l'ordre du texte ; None si le journal est illisible. Les échecs et les
    lignes à taille illisible sont ignorés."""
    if text is None:
        return None
    out = []
    for line in text.splitlines():
        m = _REPL_OK.match(line.rstrip("\r"))
        if not m:
            continue
        try:
            out.append((_local_epoch(m.group(1)), int(m.group(2)), parse_human_size(m.group(3))))
        except (ValueError, OverflowError):
            continue
    return out


def read_rotated_logs(base: str, generations: int = 1):
    """base.N.gz, base.N, …, base.1.gz, base.1 puis base concaténés (ordre
    chronologique de logrotate), N = generations ; None si aucun n'a pu être lu.
    Juste après une rotation, le dernier succès est dans .1 ou .1.gz : ne lire
    que base donnerait un crit à tort."""
    candidates = []
    for n in range(generations, 0, -1):
        candidates += [(f"{base}.{n}.gz", gzip.open), (f"{base}.{n}", open)]
    candidates.append((base, open))
    parts = []
    for path, opener in candidates:
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except (OSError, EOFError, zlib.error):
            continue
        if text and not text.endswith("\n"):
            text += "\n"
        parts.append(text)
    return "".join(parts) if parts else None


def project_days_to_full(points, free_bytes: int, now: int, window_days: int = 14):
    """Jours avant que la croissance du dépôt remplisse free_bytes.

    Moindres carrés sur les points (epoch, octets) des window_days derniers
    jours ; None si moins de 3 points ou s'ils couvrent moins de 2 jours ;
    math.inf si la pente est nulle ou négative.
    """
    lo = now - window_days * 86400
    pts = [(t, s) for t, s in points if lo <= t <= now + FUTURE_TOLERANCE_S]
    if len(pts) < 3:
        return None
    ts = [t for t, _ in pts]
    if max(ts) - min(ts) < 2 * 86400:
        return None
    n = len(pts)
    mt = sum(ts) / n
    ms = sum(s for _, s in pts) / n
    var = sum((t - mt) ** 2 for t in ts)
    slope = sum((t - mt) * (s - ms) for t, s in pts) / var   # octets par seconde
    if slope <= 0:
        return math.inf
    return free_bytes / (slope * 86400)


def eval_replication(entries, free_bytes, now: int, max_hours: int, min_days: int) -> dict:
    """Fraîcheur du dernier succès (crit au-delà de max_hours) et projection de
    remplissage de /srv/data (warn sous min_days, unknown si incalculable).

    value.days_to_full vaut null quand la croissance est nulle ou négative
    (math.inf n'est pas du JSON strict) ; le détail le dit.
    """
    if entries is None:
        return make_check("unknown", None, "journal de réplication illisible", now)
    if not entries:
        return make_check("crit", None, "aucun succès dans le journal de réplication", now)
    last_t, snaps, size = max(entries, key=lambda e: e[0])
    days = project_days_to_full([(t, s) for t, _, s in entries], free_bytes, now) \
        if free_bytes is not None else None
    value = {"last_success": last_t, "snapshots": snaps, "size": size,
             "days_to_full": None if days is None or math.isinf(days) else round(days, 1)}
    statuses, notes = [], []
    if _past_epoch(last_t, now) is None:
        statuses.append("unknown")
        notes.append("dernier succès daté du futur (horloge ?)")
    else:
        hours = (now - last_t) // 3600
        if now - last_t > max_hours * 3600:
            statuses.append("crit")
            notes.append(f"dernier succès il y a {hours} h")
        else:
            statuses.append("ok")
            notes.append(f"dernier succès il y a {hours} h, {snaps} instantanés")
    if free_bytes is None:
        statuses.append("unknown")
        notes.append("espace libre de /srv/data inconnu")
    elif days is None:
        statuses.append("unknown")
        notes.append("historique insuffisant pour la projection")
    elif math.isinf(days):
        notes.append("dépôt stable ou en baisse")
    elif days < min_days:
        statuses.append("warn")
        notes.append(f"/srv/data plein dans {days:.0f} j au rythme actuel")
    else:
        notes.append(f"/srv/data plein dans {days:.0f} j au rythme actuel")
    return make_check(worst(statuses), value, " ; ".join(notes), now)


_SNAPSHOT_NAME = re.compile(r"^\d{4}-\d\d-\d\d$")


def parse_snapshot_names(names):
    """Noms des instantanés de figer-depot (AAAA-MM-JJ, date locale) -> epochs
    de minuit local, triés ; None si la liste est illisible. Les autres noms
    (.partiel interrompu, date invalide) sont ignorés."""
    if names is None:
        return None
    out = []
    for name in names:
        if not _SNAPSHOT_NAME.match(name):
            continue
        try:
            out.append(int(time.mktime(time.strptime(name, "%Y-%m-%d"))))
        except (ValueError, OverflowError):
            continue
    return sorted(out)


def eval_snapshots(epochs, now: int, max_hours: int) -> dict:
    """Plus récent instantané figé : warn au-delà de max_hours après son minuit
    local, ou s'il n'y en a aucun. warn et non crit : le miroir lui-même est
    surveillé par replication.pugin ; ici c'est la protection contre une
    suppression côté serveur qui vieillit."""
    if epochs is None:
        return make_check("unknown", None, "répertoire des instantanés illisible", now)
    if not epochs:
        return make_check("warn", None, "aucun instantané figé", now)
    newest = max(epochs)
    day = time.strftime("%Y-%m-%d", time.localtime(newest))
    value = {"newest": newest, "count": len(epochs)}
    if _past_epoch(newest, now) is None:
        return make_check("unknown", value, f"instantané daté du futur ({day}, horloge ?)", now)
    detail = f"dernier instantané du {day}, {len(epochs)} conservés"
    if now - newest > max_hours * 3600:
        return make_check("warn", value, f"{detail} (seuil {max_hours} h)", now)
    return make_check("ok", value, detail, now)


# --- Fraîcheur, sauvegarde du rootfs, dérive ------------------------------------

def newest_mtime(path: str):
    """mtime du fichier le plus récent sous path (parcours sans suivre les
    liens symboliques, qui sont ignorés) ; None si path est absent ou ne
    contient aucun fichier. Une entrée illisible est sautée."""
    best = None
    stack = [path]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        m = entry.stat(follow_symlinks=False).st_mtime
                        if best is None or m > best:
                            best = m
                except OSError:
                    continue
    return best


def eval_freshness(mtime, now: int, max_days) -> dict:
    """Exposé seulement, sauf seuil FRESHNESS_MAX_DAYS_<dossier> : warn au-delà."""
    if mtime is None:
        return make_check("unknown", None, "aucun fichier lisible", now)
    t = int(mtime)
    days = (now - t) // 86400
    if max_days is not None and now - t > max_days * 86400:
        return make_check("warn", t, f"dernière modification il y a {days} j (seuil {max_days} j)", now)
    return make_check("ok", t, f"dernière modification il y a {days} j", now)


_ROOTFS_OK = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) OK \S+ \S+$")


def parse_rootfs_log(text):
    """Epoch (heure locale) de la dernière ligne OK de backup-rootfs.log, ou None."""
    last = None
    for line in (text or "").splitlines():
        m = _ROOTFS_OK.match(line.rstrip("\r"))
        if m:
            try:
                last = _local_epoch(m.group(1))
            except (ValueError, OverflowError):
                continue
    return last


def eval_rootfs_backup(last_ok, now: int, max_days: int) -> dict:
    if last_ok is None:
        return make_check("warn", None, "aucune sauvegarde du rootfs réussie", now)
    if _past_epoch(last_ok, now) is None:
        return make_check("unknown", last_ok, "dernière sauvegarde datée du futur (horloge ?)", now)
    days = (now - last_ok) // 86400
    status = "warn" if now - last_ok > max_days * 86400 else "ok"
    return make_check(status, last_ok, f"dernière sauvegarde il y a {days} j", now)


_MANIFEST_FILE = re.compile(r"^([0-9a-f]{64})  (/.*)$")


def parse_manifest(text):
    """Manifeste de déploiement -> {"commit", "dirty", "files": {dest: sha256}} ;
    None s'il manque commit ou dirty, ou si une ligne est mal formée."""
    if not text:
        return None
    commit = dirty = None
    files = {}
    for line in text.splitlines():
        line = line.rstrip("\r")
        if not line.strip():
            continue
        m = _MANIFEST_FILE.match(line)
        if m:
            files[m.group(2)] = m.group(1)
            continue
        m = re.match(r"^commit ([0-9a-f]{40})$", line)
        if m and commit is None:
            commit = m.group(1)
            continue
        m = re.match(r"^dirty ([01])$", line)
        if m and dirty is None:
            dirty = m.group(1) == "1"
            continue
        return None
    if commit is None or dirty is None:
        return None
    return {"commit": commit, "dirty": dirty, "files": files}


def eval_drift(manifest, actual: dict, now: int) -> dict:
    """Fichiers installés comparés au manifeste : écart ou absence -> warn."""
    if manifest is None:
        return make_check("unknown", None, "manifeste de déploiement absent ou illisible", now)
    changed, missing = [], []
    for dest, sha in sorted(manifest["files"].items()):
        got = actual.get(dest)
        if got is None:
            missing.append(dest)
        elif got != sha:
            changed.append(dest)
    value = {"commit": manifest["commit"], "dirty": manifest["dirty"],
             "files": len(manifest["files"]), "changed": changed, "missing": missing}
    notes = []
    if changed:
        notes.append("modifié(s) depuis le déploiement : " + ", ".join(changed))
    if missing:
        notes.append("absent(s) ou illisible(s) : " + ", ".join(missing))
    if not notes:
        notes.append(f"{len(manifest['files'])} fichier(s) conformes au commit {manifest['commit'][:12]}")
    if manifest["dirty"]:
        notes.append("arbre sale au déploiement")
    return make_check("warn" if changed or missing else "ok", value, " ; ".join(notes), now)


# --- Sondes ------------------------------------------------------------------

PROBE_TIMEOUT_S = 60
REPLICATION_LOG = "/var/log/repliquer-pugin.log"
ROOTFS_LOG = "/var/log/backup-rootfs.log"
# /etc/logrotate.d/nas : backup-rootfs.log en « monthly, rotate 2, maxsize 1M ».
# Une sauvegarde en échec qui dépasse 1M force une rotation hors calendrier et
# pousse le dernier OK, vieux d'une semaine, jusque dans .2.gz.
ROOTFS_LOG_GENERATIONS = 2
NOTIFY_CONF = "/etc/restic/notify.conf"
MANIFEST_PATH = "/var/lib/nas-health/manifest"
_DEV_NAME = re.compile(r"^[A-Za-z0-9]+$")


def smartctl_output_usable(rc: int) -> bool:
    """La sortie de smartctl peut-elle atteindre parse_smartctl ?

    Code retour bitmask (smartctl(8)) : bit 0 = ligne de commande, bit 1 =
    ouverture du périphérique (mais `-n standby` sort aussi en 2 quand le disque
    dort), bit 2 = commande ATA en échec ou checksum faux : sortie inutilisable.
    Bits 3 à 7 = constats sur le disque lui-même (verdict FAILED, attributs
    sous le seuil, journaux d'erreurs) : la sortie est complète et c'est elle
    qui les rapporte.
    """
    if rc == 2:
        return True
    return 0 <= rc <= 255 and rc & 0b111 == 0


KILL_GRACE_S = 5


def run_bounded(cmd, *, timeout, capture_output=False, text=False, errors=None,
                popen=subprocess.Popen, killpg=os.killpg):
    """subprocess.run(cmd, timeout=…) dont l'attente reste bornée.

    Après un timeout, subprocess.run tue le processus puis appelle wait() sans
    borne : un smartctl en état D (disque mourant) figerait le collecteur. Ici
    le processus démarre dans sa propre session ; au timeout, tout son groupe
    reçoit SIGKILL, on attend encore KILL_GRACE_S, puis on l'abandonne. Dans
    tous les cas de timeout, TimeoutExpired est levée. `popen` et `killpg` sont
    injectables pour les tests.
    """
    pipe = subprocess.PIPE if capture_output else None
    proc = popen(cmd, stdout=pipe, stderr=pipe, text=text, errors=errors,
                 start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            out, err = proc.communicate(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            out = err = None   # processus impossible à tuer : abandonné
        raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err) from None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


# Dossier de premier niveau créé par mkfs.ext4, vide : sa fraîcheur serait
# unknown en permanence.
_UNWATCHED_TOP_DIRS = ("lost+found",)


def is_watched_top_dir(name: str) -> bool:
    """Un dossier de 1er niveau de DATA_MOUNT reçoit-il un contrôle de fraîcheur ?
    Non pour les noms cachés (dont « . » et « .. ») et lost+found."""
    return bool(name) and not name.startswith(".") and name not in _UNWATCHED_TOP_DIRS


def _read_file(path: str, missing_ok: bool = False):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise


class Probes:
    """Entrées-sorties réelles du NAS, une méthode par source.

    Chaque méthode rend le texte ou la valeur brute, ou lève. Une commande qui
    dépasse PROBE_TIMEOUT_S ou sort en erreur rend None : une sortie tronquée
    n'atteint jamais les fonctions pures. `run` est injectable pour les tests.
    """

    def __init__(self, cfg: dict, run=run_bounded):
        self.cfg = cfg
        self._run_fn = run
        self.array = os.path.basename(str(cfg["DATA_DEVICE"]))

    def _run(self, cmd):
        try:
            return self._run_fn(cmd, timeout=PROBE_TIMEOUT_S, capture_output=True,
                                text=True, errors="replace")
        except subprocess.TimeoutExpired:
            return None

    def _run_ok(self, cmd):
        r = self._run(cmd)
        return r.stdout if r is not None and r.returncode == 0 else None

    def _pidof(self, name):
        r = self._run(["pidof", name])
        if r is None or r.returncode not in (0, 1):
            return None
        return r.returncode == 0

    def _md(self, attr):
        return _read_file(f"/sys/block/{self.array}/md/{attr}").strip()

    def mdstat(self):
        return _read_file("/proc/mdstat")

    def sync_action(self):
        return self._md("sync_action")

    def last_sync_action(self):
        return self._md("last_sync_action")

    def mismatch_cnt(self):
        return int(self._md("mismatch_cnt"))

    def dmesg(self):
        return self._run_ok(["dmesg"])

    def btime(self):
        m = re.search(r"^btime\s+(\d+)", _read_file("/proc/stat"), re.MULTILINE)
        if not m:
            raise ValueError("btime absent de /proc/stat")
        return int(m.group(1))

    def smartctl(self, dev):
        if not _DEV_NAME.match(dev):
            raise ValueError(f"nom de disque invalide : {dev!r}")
        r = self._run(["smartctl", "-n", "standby", "-H", "-A", f"/dev/{dev}"])
        if r is None or not smartctl_output_usable(r.returncode):
            return None
        return r.stdout

    def smartd_running(self):
        return self._pidof("smartd")

    def ntp_running(self):
        return self._pidof("ntpd")

    def mounts(self):
        return _read_file("/proc/mounts")

    def statvfs(self, mount):
        return os.statvfs(mount)

    def tune2fs(self, device):
        return self._run_ok(["tune2fs", "-l", device])

    def replication_log(self):
        return read_rotated_logs(REPLICATION_LOG)

    def snapshot_names(self):
        """Sous-répertoires de SNAPSHOTS_DIR ; [] s'il n'existe pas encore
        (avant le premier gel de figer-depot)."""
        try:
            with os.scandir(self.cfg["SNAPSHOTS_DIR"]) as it:
                return [e.name for e in it if e.is_dir(follow_symlinks=False)]
        except FileNotFoundError:
            return []

    def notify_conf(self):
        return _read_file(NOTIFY_CONF, missing_ok=True)

    rootfs_log_path = ROOTFS_LOG

    def rootfs_log(self):
        return read_rotated_logs(self.rootfs_log_path, ROOTFS_LOG_GENERATIONS)

    def manifest(self):
        return _read_file(MANIFEST_PATH, missing_ok=True)

    def sha256(self, path):
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 16), b""):
                    h.update(chunk)
        except FileNotFoundError:
            return None
        return h.hexdigest()

    def top_dirs(self):
        with os.scandir(self.cfg["DATA_MOUNT"]) as it:
            return sorted(e.name for e in it
                          if is_watched_top_dir(e.name) and e.is_dir(follow_symlinks=False))

    def newest_mtime(self, path):
        return newest_mtime(path)


# --- Collecte ----------------------------------------------------------------

def _soft(fn, *args):
    """fn(*args), ou None si la sonde lève : pour une donnée secondaire dont
    l'absence est déjà rendue « illisible » par la fonction d'évaluation."""
    try:
        return fn(*args)
    except Exception:
        return None


def _once(fn):
    """Sonde partagée entre plusieurs contrôles : appelée une seule fois, son
    exception relevée pour chaque contrôle qui la consulte."""
    box = []

    def get():
        if not box:
            try:
                box.append((True, fn()))
            except Exception as e:
                box.append((False, e))
        ok, v = box[0]
        if ok:
            return v
        raise v
    return get


def _valid_check(c) -> bool:
    return (isinstance(c, dict) and c.get("status") in STATUSES
            and _is_epoch(c.get("checked_at")) and "value" in c and "detail" in c)


def _reusable(c, now: int, period: int) -> bool:
    """Contrôle coûteux réutilisable tel quel ? Jamais s'il est unknown : un
    échec passager (timeout de smartctl) est retenté au passage suivant."""
    return (_valid_check(c) and c["status"] != "unknown"
            and 0 <= now - c["checked_at"] < period)


def collect(prev, probes, cfg: dict, now: int, force: bool = False,
            rebaseline_smart: bool = False) -> dict:
    """Nouvel état complet ; `prev` (état précédent, éventuellement abîmé) n'est
    pas modifié. Chaque contrôle est isolé : une sonde qui lève rend ce
    contrôle-là unknown, avec l'exception dans detail."""
    force = force or rebaseline_smart
    prev = prev if isinstance(prev, dict) else {}
    prev_checks = prev.get("checks") if isinstance(prev.get("checks"), dict) else {}
    prev_memo = prev.get("memo") if isinstance(prev.get("memo"), dict) else {}
    period = cfg["EXPENSIVE_PERIOD_S"]
    data_mount = cfg["DATA_MOUNT"]
    array = os.path.basename(str(cfg["DATA_DEVICE"]))
    checks = {}

    def run(name, fn):
        try:
            checks[name] = fn()
        except Exception as e:
            checks[name] = make_check("unknown", None, f"{type(e).__name__}: {e}", now)

    def get_mounts():
        text = mounts_text()
        return parse_mounts(text) if text is not None else None

    mounts_text = _once(probes.mounts)
    dmesg = _once(probes.dmesg)

    # RAID : une lecture de /proc/mdstat qui échoue donne unknown, pas crit.
    def raid():
        text = probes.mdstat()
        if text is None:
            return make_check("unknown", None, "/proc/mdstat illisible", now)
        return eval_raid(parse_mdstat(text, array), _soft(probes.mismatch_cnt), now)
    run("raid", raid)

    # Scrub : last_sync_action vient de sysfs, jamais de l'état précédent.
    old_scrub = prev_memo.get("scrub")
    scrub_memo = {"value": old_scrub}

    def scrub():
        text = _soft(dmesg)
        bt = _soft(probes.btime)
        done = interrupted = None
        if text is not None and bt is not None:
            done = parse_dmesg_check_done(text, bt, array)
            interrupted = parse_dmesg_check_interrupted(text, bt, array)
        memo = update_scrub_memo(old_scrub, _soft(probes.sync_action),
                                 _soft(probes.last_sync_action), done, now,
                                 dmesg_interrupted=interrupted)
        scrub_memo["value"] = memo
        return eval_scrub(memo, now, cfg["SCRUB_MAX_DAYS"])
    run("scrub", scrub)

    # SMART : contrôle coûteux, ligne de base mémorisée par disque.
    old_base = prev_memo.get("smart_baseline")
    baselines = {} if rebaseline_smart or not isinstance(old_base, dict) else {
        k: dict(v) for k, v in old_base.items() if isinstance(v, dict)}
    for dev in str(cfg["SMART_DEVICES"]).split():
        name = f"smart.{dev}"
        old = prev_checks.get(name)
        if not force and _reusable(old, now, period):
            checks[name] = old
            continue

        def smart(dev=dev, old=old):
            check, base = eval_smart(parse_smartctl(probes.smartctl(dev)), baselines.get(dev),
                                     old if _valid_check(old) else None, now,
                                     cfg["SMART_STALE_S"])
            if base is not None:
                baselines[dev] = base
            return check
        run(name, smart)

    run("smartd", lambda: eval_smartd(probes.smartd_running(), now))

    def space(mount):
        mounts = get_mounts()
        st = probes.statvfs(mount) if mounts is not None and mount in mounts else None
        return eval_space(mount, mounts, st, cfg["SPACE_WARN_PCT"], cfg["SPACE_CRIT_PCT"], now)
    for mount in ("/", data_mount):
        run(f"space.{mount}", lambda mount=mount: space(mount))

    def replication():
        sp = checks.get(f"space.{data_mount}")
        free = sp["value"]["avail"] if sp and sp["status"] != "unknown" else None
        entries = parse_replication_log(probes.replication_log())
        return eval_replication(entries, free, now, cfg["REPLICATION_MAX_HOURS"],
                                cfg["PROJECTION_MIN_DAYS"])
    run("replication.pugin", replication)
    run("replication.snapshots", lambda: eval_snapshots(
        parse_snapshot_names(probes.snapshot_names()), now, cfg["SNAPSHOTS_MAX_HOURS"]))

    # Fraîcheur : contrôle coûteux, un par dossier de 1er niveau. Si /srv/data
    # n'est pas monté, le parcours mesurerait un dossier vide du rootfs.
    def freshness():
        mounts = get_mounts()
        if mounts is None or data_mount not in mounts:
            raise RuntimeError(f"{data_mount} non monté ou /proc/mounts illisible")
        for d in filter(is_watched_top_dir, probes.top_dirs()):
            name = f"freshness.{d}"
            old = prev_checks.get(name)
            if not force and _reusable(old, now, period):
                checks[name] = old
                continue
            run(name, lambda d=d: eval_freshness(
                probes.newest_mtime(os.path.join(data_mount, d)), now,
                cfg.get(FRESHNESS_PREFIX + d)))
    try:
        freshness()
    except Exception as e:
        checks["freshness"] = make_check("unknown", None, f"{type(e).__name__}: {e}", now)

    run("rootfs_backup", lambda: eval_rootfs_backup(parse_rootfs_log(probes.rootfs_log()), now,
                                                    cfg["ROOTFS_BACKUP_MAX_DAYS"]))

    def filesystems():
        mounts = get_mounts()
        required = ["/", data_mount]
        errors = {}
        for point in required:
            info = (mounts or {}).get(point)
            errors[point] = (parse_tune2fs_errors(_soft(probes.tune2fs, info["device"]))
                             if info else None)
        return eval_filesystems(mounts, errors, required, now)
    run("filesystems", filesystems)

    run("ata_errors", lambda: eval_ata(count_ata_errors(dmesg()), now))
    run("clock", lambda: eval_clock(now, _soft(probes.ntp_running), cfg["MIN_YEAR"]))
    run("notify_config", lambda: eval_notify(probes.notify_conf(), now))

    def drift():
        manifest = parse_manifest(probes.manifest())
        actual = {dest: _soft(probes.sha256, dest) for dest in (manifest or {}).get("files", {})}
        return eval_drift(manifest, actual, now)
    run("drift", drift)

    return {"version": 1, "generated_at": int(now),
            "status": worst(c["status"] for c in checks.values()),
            "checks": checks,
            "memo": {"scrub": scrub_memo["value"], "smart_baseline": baselines}}


def write_state_atomic(path: str, state: dict) -> None:
    """Écrit `state` en JSON strict (pas de NaN ni d'infini) dans un fichier
    temporaire du même répertoire, fsync, puis rename : un lecteur voit
    l'ancien état ou le nouveau, jamais un fichier tronqué."""
    data = json.dumps(state, allow_nan=False, ensure_ascii=False, sort_keys=True) + "\n"
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _load_state(path: str):
    """État précédent, ou None s'il est absent, illisible, tronqué ou mal typé."""
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    return state if isinstance(state, dict) else None


def main(argv=None, probes=None, now=None, out=None, err=None) -> int:
    """Point d'entrée cron. Sort en 0 même si le statut est crit (c'est une
    donnée), en 1 seulement si l'état n'a pas pu être écrit. `probes`, `now`,
    `out` et `err` ne servent qu'aux tests."""
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    ap = argparse.ArgumentParser(prog="nas-health", description="Collecteur de santé du NAS.")
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--config", default=DEFAULTS_PATH)
    ap.add_argument("--force", action="store_true",
                    help="recalculer aussi les contrôles coûteux (SMART, fraîcheur)")
    ap.add_argument("--rebaseline-smart", action="store_true",
                    help="refixer la ligne de base SMART (après remplacement d'un disque)")
    args = ap.parse_args(argv)

    try:
        cfg_text = _read_file(args.config, missing_ok=True)
    except (OSError, ValueError) as e:
        print(f"nas-health: configuration illisible, défauts utilisés : {e}", file=err)
        cfg_text = None
    cfg = load_config(cfg_text)
    prev = _load_state(args.state)
    now = int(time.time()) if now is None else int(now)
    state = collect(prev, probes if probes is not None else Probes(cfg), cfg, now,
                    force=args.force, rebaseline_smart=args.rebaseline_smart)
    try:
        d = os.path.dirname(os.path.abspath(args.state))
        if not os.path.isdir(d):
            os.makedirs(d, mode=0o755)
            os.chmod(d, 0o755)
        write_state_atomic(args.state, state)
    except (OSError, ValueError) as e:
        print(f"nas-health: écriture de {args.state} impossible : {e}", file=err)
        return 1
    if prev is None or prev.get("status") != state["status"]:
        bad = ", ".join(f"{k}={c['status']}" for k, c in sorted(state["checks"].items())
                        if c["status"] != "ok")
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))} "
              f"statut {state['status']}" + (f" ({bad})" if bad else ""), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
