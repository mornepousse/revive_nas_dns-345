# Fiabilisation du DNS-345 — plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal :** le NAS mesure sa santé et la sert dans `/api/status` (bloc A), tout ce
qui tourne dessus est dans le dépôt et le rootfs est sauvegardé (B),
`patch_uboot.py` est couvert par des tests (C).

**Architecture :** `scripts/nas_health.py` = fonctions pures de parsing et
d'évaluation, plus une couche « sondes » (I/O) et un `main()` lancé par cron
toutes les 5 min, qui écrit `/var/lib/nas-health/state.json` de façon atomique.
`webui.py` ne fait plus de `smartctl` ni de lecture de `/proc/mdstat` : il sert
cet état. Les scripts du NAS vivent dans `scripts/nas/` et sont poussés par
`scripts/deploy.sh` depuis la machine de dev, selon une table
`scripts/nas/deploy.manifest`.

**Tech Stack :** Python 3.11 (Bookworm), bibliothèque standard seule ; POSIX sh et
bash ; `unittest` ; shellcheck ; sysvinit + cron.

**Spec :** `docs/superpowers/specs/2026-11-28-fiabilisation-design.md`

**Branche :** `fiabilisation` (jamais `main`).

## Global Constraints

- Dépôt **public** : aucun secret, clé, URL de webhook ni IPv4 publique dans un fichier suivi. IPv4 RFC 1918 tolérées.
- Python : bibliothèque standard seule, rien via pip ; valide pour `ast.parse`.
- sysvinit : cron et scripts init, aucune unité ni timer systemd.
- `shellcheck -S warning` propre sur tout shell suivi.
- Tests hors cible : lancés par `test/host_checks.sh` porte 6 (`test/unit_*.sh`, exécutés par `sh`), parallel-safe (fichiers temporaires dans `mktemp -d` / `tempfile`, aucun état global muté), sans matériel. `test/run_tests.sh` ne tourne que sur le NAS.
- Python dans les tests : `python3 -B` (aucun `__pycache__` dans le dépôt), `TZ=UTC` imposé par le lanceur.
- Statuts : `ok | warn | crit | unknown`. **Un contrôle qui n'a pas pu s'exécuter rend `unknown`, jamais `ok`.**
- Ordre de gravité pour le statut global : `ok < warn < unknown < crit` (une mesure absente peut cacher un crit, elle passe donc devant warn).
- Forme d'un contrôle : `{"status": …, "value": …, "detail": "…", "checked_at": <epoch int>}`.
- Seuils par défaut (surchargeables dans `/etc/default/nas-health`) : espace ≥ 85 % warn, ≥ 95 % crit ; scrub > 40 j warn ; réplication > 36 h crit ; projection de remplissage < 60 j warn ; sauvegarde rootfs > 8 j warn ; année < 2026 crit ; période des contrôles coûteux 3600 s ; état servi périmé au-delà de 15 min.
- SMART attributs 5 et 199 : comparés à une **ligne de base** mémorisée au premier relevé de chaque disque (choix de Mae, 2026-11-28) ; warn tant que valeur > base ; réinitialisée par `nas-health --rebaseline-smart`.
- Aucun test ne modifie un fichier de `uboot/` (lecture `'rb'` seulement).
- Si un test révèle un défaut de `patch_uboot.py` : **arrêt, on en parle à Mae** avant de corriger. Seule modification permise sans discussion : le commentaire « 101 bytes with null » → « 102 bytes with null ».
- Compatibilité `/api/status` : les clés `uptime`, `temps`, `fan`, `load`, `memory`, `raid`, `smart[].dev/health/temp`, `services` restent (consommées par `ha-monitoring.yaml`).

## Décisions prises pour les points « laissés au builder »

- **Date du dernier scrub** : pas de journal système sur le NAS (busybox-syslogd en mémoire, ni `syslog` ni `kern.log`). Deux sources combinées : la ligne noyau `md: md0: data-check done.` dans `dmesg` (horodatage relatif au boot, converti avec `btime` de `/proc/stat`), et l'observation par le collecteur de la transition `sync_action` `check` → `idle`, mémorisée dans `state.json`. Tant qu'aucun scrub n'est vu et que l'observation dure depuis moins de 40 j : `unknown`. (Prochain `checkarray` : dimanche 6 décembre 2026, donc `unknown` pendant environ une semaine après le déploiement.)
- **Archive rootfs** : `tar --one-file-system` | `gzip -1` sous `nice`/`ionice -c3` (xz est trop lent sur l'ARMv5), vérifiée par `gzip -t`.
- **SMART sans réveil** : `smartctl -n standby -H -A`. Un disque en veille garde son relevé précédent (avec son `checked_at`) ; au-delà de 24 h sans relevé : `unknown`.
- **Fixtures** : sorties réelles capturées une fois sur le NAS, en lecture seule (sans numéros de série : `smartctl -AH`, jamais `-i`), plus des cas de panne fabriqués dans les tests en modifiant ces textes.
- **`/root/transfert.sh`** : copie ponctuelle des médias de pugin, lancée à la main ; il contient une IPv4 publique et un compte. **Pas importé.** Le README le mentionne comme hors dépôt.
- **Faux positifs de la porte secrets** : `8.8.8.8` (README, `do_config.sh`) est une IP publique connue qui ne révèle rien → liste blanche explicite de résolveurs publics dans la porte.

## Review Focus

1. **Une sonde qui pend ou lève** (`smartctl` bloqué sur un disque mourant, `tune2fs` absent) : le collecteur doit quand même écrire l'état, ce contrôle-là en `unknown` avec l'erreur dans `detail`, les autres intacts. → test `test_probe_exception_gives_unknown_others_intact` (Tâche 10) ; timeout de 60 s sur chaque sous-processus.
2. **`state.json` tronqué ou illisible** (coupure de courant, version antérieure) : le collecteur repart d'un état vide sans planter ; `webui` répond `health.status = "unknown"`, jamais une erreur 500. → `test_corrupt_previous_state_is_ignored` (T10), `test_load_health_corrupt_is_unknown` (T11).
3. **Rotation de `repliquer-pugin.log`** : juste après la rotation, la dernière ligne de succès est dans `.1` ou `.1.gz` ; ne lire que le fichier courant donnerait un crit à tort chaque semaine. → `test_read_rotated_logs_includes_gz` (T8).
4. **`/srv/data` non monté** : `statvfs("/srv/data")` mesurerait alors le rootfs, le parcours de fraîcheur un dossier vide, et la sauvegarde remplirait `/`. Doit donner `crit`/`unknown`, pas `ok`. → `test_space_unmounted_is_unknown`, `test_filesystems_missing_mount_is_crit` (T7), `test_dest_not_on_md0_refused` (T14).
5. **Horloge qui saute** (état écrit pendant un boot en 1970, ou dans le futur) : un `generated_at` à plus de 60 s dans le futur rend l'état `unknown` côté API. → `test_load_health_future_is_unknown` (T11).

---

## Interfaces partagées (référence pour tous les lots)

`scripts/nas_health.py` — noms et signatures fixés ici, utilisés d'une tâche à l'autre :

```python
STATUSES = ("ok", "warn", "crit", "unknown")
SEVERITY = {"ok": 0, "warn": 1, "unknown": 2, "crit": 3}
DEFAULTS: dict[str, int | str]   # SPACE_WARN_PCT=85, SPACE_CRIT_PCT=95, SCRUB_MAX_DAYS=40,
                                 # REPLICATION_MAX_HOURS=36, PROJECTION_MIN_DAYS=60,
                                 # ROOTFS_BACKUP_MAX_DAYS=8, MIN_YEAR=2026, EXPENSIVE_PERIOD_S=3600,
                                 # SMART_STALE_S=86400, SMART_DEVICES="sda sdb sdc sdd",
                                 # DATA_MOUNT="/srv/data", DATA_DEVICE="/dev/md0", ROOT_DEVICE="/dev/sda1"
                                 # + clés optionnelles FRESHNESS_MAX_DAYS_<dossier>

def worst(statuses) -> str
def make_check(status: str, value, detail: str, now: int) -> dict
def parse_defaults(text: str) -> dict[str, str]
def load_config(text: str | None) -> dict           # DEFAULTS fusionnés, entiers convertis

def parse_mdstat(text: str, array: str = "md0") -> dict | None
def eval_raid(md: dict | None, mismatch_cnt: int | None, now: int) -> dict
def parse_dmesg_check_done(dmesg: str, btime: int, array: str = "md0") -> int | None
def update_scrub_memo(memo: dict | None, sync_action: str | None,
                      last_sync_action: str | None, dmesg_done: int | None, now: int) -> dict
def eval_scrub(memo: dict, now: int, max_days: int) -> dict

def parse_smartctl(text: str | None) -> dict | None
def eval_smart(parsed: dict | None, baseline: dict | None, prev: dict | None,
               now: int, stale_s: int) -> tuple[dict, dict | None]   # (check, nouvelle base)
def eval_smartd(running: bool | None, now: int) -> dict

def parse_mounts(text: str) -> dict[str, dict]      # point -> {"device","fstype","options":[...]}
def eval_space(mount: str, mounts: dict | None, st, warn: int, crit: int, now: int) -> dict
def parse_tune2fs_errors(text: str | None) -> int | None
def eval_filesystems(mounts: dict | None, errors: dict[str, int | None],
                     required: list[str], now: int) -> dict
def count_ata_errors(dmesg: str | None) -> int | None
def eval_ata(n: int | None, now: int) -> dict
def eval_clock(now: int, ntp_running: bool | None, min_year: int) -> dict
def parse_notify_conf(text: str | None) -> bool
def eval_notify(text: str | None, now: int) -> dict

def parse_human_size(s: str) -> int
def parse_replication_log(text: str | None) -> list[tuple[int, int, int]] | None  # (epoch, instantanés, octets)
def read_rotated_logs(base: str) -> str | None      # base.1.gz, base.1, base concaténés, dans l'ordre chronologique
def project_days_to_full(points: list[tuple[int, int]], free_bytes: int,
                         now: int, window_days: int = 14) -> float | None
def eval_replication(entries, free_bytes: int | None, now: int,
                     max_hours: int, min_days: int) -> dict

def newest_mtime(path: str) -> float | None
def eval_freshness(mtime: float | None, now: int, max_days: int | None) -> dict
def parse_rootfs_log(text: str | None) -> int | None
def eval_rootfs_backup(last_ok: int | None, now: int, max_days: int) -> dict
def parse_manifest(text: str | None) -> dict | None   # {"commit","dirty": bool,"files": {dest: sha256}}
def eval_drift(manifest: dict | None, actual: dict[str, str | None], now: int) -> dict

class Probes: ...                                    # I/O réelles, une méthode par source (Tâche 10)
def collect(prev: dict | None, probes, cfg: dict, now: int, force: bool = False,
            rebaseline_smart: bool = False) -> dict
def write_state_atomic(path: str, state: dict) -> None
def main(argv: list[str] | None = None) -> int
```

Forme de `state.json` :

```json
{"version": 1, "generated_at": 0, "status": "ok",
 "checks": {"raid": {"status": "ok", "value": {}, "detail": "", "checked_at": 0}},
 "memo": {"scrub": {"observing_since": 0, "in_check": false, "last_completed": null},
          "smart_baseline": {"sda": {"5": 0, "199": 0}}}}
```

`value` de `raid` : `{"state": "clean|degraded|syncing|missing|inactive", "map": "UUUU", "devices": [4, 4], "action": null, "progress": null, "mismatch_cnt": 0}`.
`value` de `smart.<dev>` : `{"health": "PASSED|FAILED", "temp": int|null, "hours": int|null, "realloc": int, "pending": int, "offline_unc": int, "crc": int}`.
`value` de `space.<mount>` : `{"pct": int, "total": int, "avail": int}` (octets).

Lancement des tests Python : `test/unit_python.sh` (Tâche 1) exécute
`TZ=UTC python3 -B -m unittest discover -s test -p 'test_*.py'` (sans `-t .` : `test/` n'a pas de `__init__.py`). Chaque fichier
de test ajoute `scripts/` à `sys.path` pour importer le module.

---

- [x] Lot 1 : bloc C et portes de test

### Tâche 1 : Tests de niveau 1 de `patch_uboot.py` (image synthétique)

**Files :**
- Create : `test/test_patch_uboot.py`, `test/unit_python.sh`
- Modify : `test/host_checks.sh` (ajouter `'test/*.py'` à `PY_FILES`)

**Interfaces :**
- Consumes : `patch_uboot.calculate_data_checksum`, `patch_uboot.patch`, constantes `RECOVERY_BOOTCMD_OFFSET`, `RECOVERY_BOOTCMD_MAXLEN`, `DATA_CHECKSUM_OFFSET`, `ORIGINAL_BOOTCMD`, `DEFAULT_BOOTCMD`.
- Produces : `test/unit_python.sh`, lanceur de tous les `test/test_*.py`, utilisé par les tâches suivantes.

- [ ] **Étape 1 : écrire `test/unit_python.sh`** — `#!/bin/sh`, `cd` à la racine, `TZ=UTC exec python3 -B -m unittest discover -s test -p 'test_*.py'` (sans `-t .` : `test/` n'a pas de `__init__.py`) ; la dernière ligne de sortie (`OK`, `OK (skipped=N)`) est celle qu'affiche la porte 6.

- [ ] **Étape 2 : écrire `test/test_patch_uboot.py`**

Fabrique `make_image() -> bytearray` : `random.Random(345).randbytes(1 << 20)`,
`ORIGINAL_BOOTCMD` (101 caractères) + `b"\0"` à `0x4FAAD`, `b"root=SENTINEL\0"` à
`0x4FB13`, puis le checksum calculé, écrit en `<I` à `0x73E5C`. Un garde-fou en tête :
`assert len(ORIGINAL_BOOTCMD) == 101`.

```python
BOOT, BOOT_END = 0x4FAAD, 0x4FAAD + 101
CK, CK_END = 0x73E5C, 0x73E60

def changed(a, b): return [i for i in range(len(a)) if a[i] != b[i]]

def test_checksum_matches_stored(self):
    img = make_image()
    self.assertEqual(calculate_data_checksum(img), struct.unpack_from("<I", img, CK)[0])

def test_patch_touches_only_bootcmd_and_checksum(self):
    img = make_image(); orig = bytes(img)
    patch(img, DEFAULT_BOOTCMD)
    for i in changed(orig, img):
        self.assertTrue(BOOT <= i < BOOT_END or CK <= i < CK_END, hex(i))
    self.assertEqual(img[0x4FB13:0x4FB13 + 14], b"root=SENTINEL\0")

def test_checksum_valid_after_patch(self): ...       # recalculé == stocké
def test_repatch_leaves_no_residue(self):
    a = make_image(); patch(a, "A" * 100); patch(a, DEFAULT_BOOTCMD)
    b = make_image(); patch(b, DEFAULT_BOOTCMD)
    self.assertEqual(a, b)
def test_maxlen_accepted(self): ...                  # "x" * RECOVERY_BOOTCMD_MAXLEN passe
def test_too_long_rejected_image_intact(self):
    img = make_image(); orig = bytes(img)
    with self.assertRaises(SystemExit) as cm:
        patch(img, "x" * (RECOVERY_BOOTCMD_MAXLEN + 1))
    self.assertNotEqual(cm.exception.code, 0)
    self.assertEqual(bytes(img), orig)
```

- [ ] **Étape 3 : lancer** `sh test/unit_python.sh` — attendu : `OK` (tests de caractérisation d'un code existant : verts d'emblée).

- [ ] **Étape 4 : vérifier que les tests mordent (mutations)** — une par une, puis `git checkout scripts/patch_uboot.py` après chacune :
  `RECOVERY_BOOTCMD_OFFSET = 0x4FAAE` → rouge ; `DATA_CHECKSUM_OFFSET = 0x73E58` → rouge ; `RECOVERY_BOOTCMD_MAXLEN = 101` → rouge (`test_too_long_rejected_image_intact` : 101 caractères acceptés) ; boucle du checksum sur `DATA_SIZE` au lieu de `DATA_SIZE - 4` → rouge. Noter le résultat de chaque mutation dans le message de commit.

- [ ] **Étape 5 : ajouter `'test/*.py'` à `PY_FILES` dans `host_checks.sh`, lancer** `bash test/host_checks.sh | tail -5` — attendu : tout vert, `git status` sans `__pycache__`.

- [ ] **Étape 6 : commit** `test(uboot): tests de niveau 1 sur image synthétique`.

### Tâche 2 : Test de niveau 2 (image réelle) et correction du commentaire

**Files :**
- Create : `test/uboot_real_check.py`, `test/unit_uboot_real.sh`
- Modify : `scripts/patch_uboot.py` (commentaire seul, ligne `0x4FAAD: hardcoded recovery bootcmd (101 bytes with null)` → `(102 bytes with null)`)

**Interfaces :**
- Consumes : `patch_uboot.patch`, `DEFAULT_BOOTCMD`.

- [ ] **Étape 1 : écrire `test/uboot_real_check.py`** — `EXPECTED_SHA256 = "dd4b650c5fcebbde203a2b34f24f6fe5719140b324f28d8f74b5ece8cb21f855"`. Si `uboot/uboot_recovery.bin` est absent : imprime `SKIP: uboot/uboot_recovery.bin absent (clone propre) — niveau 2 non vérifié`, sort en 0. Sinon : lit en `'rb'` dans un `bytearray`, `patch(data, DEFAULT_BOOTCMD)` **en mémoire**, compare le sha256 ; `OK: …` et 0, ou `FAIL: sha256 <obtenu> != attendu` et 1.
- [ ] **Étape 2 : écrire `test/unit_uboot_real.sh`** (`#!/bin/sh`, `cd` racine, `exec python3 -B test/uboot_real_check.py`).
- [ ] **Étape 3 : lancer** `sh test/unit_uboot_real.sh` — attendu sur la machine de dev actuelle : `SKIP: …` (le fichier n'y est pas ; `uboot/` ne contient que `uboot_debian.bin` et les dumps d'env). Vérifier la branche rouge : copier temporairement `uboot/uboot_debian.bin` sous un nom de test et pointer le script dessus par la variable d'environnement `UBOOT_RECOVERY` (que le script accepte, défaut `uboot/uboot_recovery.bin`) → attendu `FAIL` (ancien bootcmd, autre sha). Supprimer la copie.
- [ ] **Étape 4 : corriger le commentaire 101 → 102** dans `patch_uboot.py`, relancer `sh test/unit_python.sh` → `OK`.
- [ ] **Étape 5 : commit** `test(uboot): niveau 2 sur image réelle (SKIP explicite si absente)`.

### Tâche 3 : Porte « aucun secret dans les fichiers suivis »

**Files :**
- Create : `test/secret_scan.py`, `test/test_secret_scan.py`
- Modify : `test/host_checks.sh` (porte 8, phase rapide, après la porte 6), `CLAUDE.md` (tableau des portes)

**Interfaces :**
- Produces : `scan_text(path: str, text: str) -> list[str]` (une ligne `path:lineno: motif` par trouvaille), `main() -> int` (parcourt `git ls-files`, saute les fichiers contenant un octet NUL, sort en 1 s'il trouve quelque chose).

- [ ] **Étape 1 : écrire `test/test_secret_scan.py`** — les échantillons sont **assemblés à l'exécution** (concaténation) pour que le fichier de test ne déclenche pas la porte lui-même :

```python
def test_discord_webhook(self):   assert scan_text("f", "url=https://discord.com/api/" + "webhooks/123/abc")
def test_private_key(self):       assert scan_text("f", "-----BEGIN " + "OPENSSH PRIVATE KEY-----")
def test_password_assignment(self): assert scan_text("f", "pass" + "word = 'hunter22xyz'")
def test_token_assignment(self):  assert scan_text("f", "TOK" + "EN=abcdef0123456789")
def test_public_ipv4(self):       assert scan_text("f", "SRC=user@93.184." + "216.34")
def test_private_ipv4_ok(self):   assert scan_text("f", "192.168.1.27 10.0.0.1 172.16.0.1") == []
def test_special_ipv4_ok(self):   assert scan_text("f", "0.0.0.0 127.0.0.1 255.255.255.255") == []
def test_allowlisted_resolver(self): assert scan_text("f", "nameserver 8.8.8.8") == []
def test_variable_reference_ok(self): assert scan_text("f", 'PASSWORD="$PASS_FILE"') == []
def test_placeholder_ok(self):    assert scan_text("f", "token: <TOKEN>") == []
def test_version_string_ok(self): assert scan_text("f", "U-Boot 1.1.4 Marvell 3.5.9") == []
```

- [ ] **Étape 2 : lancer** `sh test/unit_python.sh` — attendu : FAIL, `ModuleNotFoundError: secret_scan`.
- [ ] **Étape 3 : implémenter `test/secret_scan.py`** — motifs :
  webhook `https?://(?:[\w-]+\.)?discord(?:app)?\.com/api/webhooks/\S+` et `hooks\.slack\.com/services/\S+` ;
  clé `-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----` ;
  affectation `(?i)\b(?:password|passwd|passe|mot_de_passe|token|secret|api_?key)\b["']?\s*[:=]\s*["']?(?![$<{])[^\s"']{8,}` ;
  IPv4 `\b(?:\d{1,3}\.){3}\d{1,3}\b`, signalée si `ipaddress.ip_address(x).is_global` et absente de `ALLOWED_PUBLIC_IPV4 = {"8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1", "9.9.9.9"}` (adresse invalide = ignorée).
- [ ] **Étape 4 : lancer** `sh test/unit_python.sh` → `OK` ; puis `python3 -B test/secret_scan.py; echo $?` → `0` sur le dépôt actuel (sinon : corriger le fichier fautif, ne pas élargir la liste blanche sans le signaler).
- [ ] **Étape 5 : porte 8 dans `host_checks.sh`** (`note "8. aucun secret dans les fichiers suivis"`, `python3 -B test/secret_scan.py`), en-tête d'usage mis à jour (`phase rapide (portes 1 à 6 et 8)`) ; dans `CLAUDE.md`, ligne `| 8 | aucun secret suivi : webhook, clé privée, mot de passe/jeton, IPv4 publique | fast |`. Vérifier qu'elle mord : `printf 'SRC=93.184.%s\n' 216.34 > test/_probe.txt && git add -N test/_probe.txt && bash test/host_checks.sh; git rm --cached -q test/_probe.txt; rm test/_probe.txt` → porte 8 rouge.
- [ ] **Étape 6 : `bash test/host_checks.sh && bash test/host_checks.sh --strict`** → vert. **Commit** `test: porte 8, aucun secret dans les fichiers suivis`.

---

- [x] Lot 2 : collecteur, fonctions pures (première moitié)

### Tâche 4 : Socle du module et fixtures réelles

**Files :**
- Create : `scripts/nas_health.py`, `test/test_nas_health_core.py`, `test/fixtures/nas_health/` (fichiers ci-dessous)

**Interfaces :**
- Produces : `STATUSES`, `SEVERITY`, `DEFAULTS`, `worst`, `make_check`, `parse_defaults`, `load_config` (signatures en tête du plan).

- [ ] **Étape 1 : capturer les fixtures, en lecture seule** (`ssh root@192.168.1.27`) : `cat /proc/mdstat` → `mdstat_clean.txt` ; `smartctl -AH /dev/sda` → `smartctl_sda.txt` (jamais `-i`) ; `tune2fs -l /dev/md0` → `tune2fs_md0.txt` ; `cat /proc/mounts` → `mounts.txt` ; `tail -20 /var/log/repliquer-pugin.log` → `repliquer.log` ; `dmesg | head -400` → `dmesg_boot.txt`. Relire chaque fichier avant commit : aucun numéro de série, aucune IPv4 publique (`python3 -B test/secret_scan.py` après `git add`).
- [ ] **Étape 2 : écrire les tests**

```python
def test_worst_order(self):
    self.assertEqual(worst(["ok", "warn"]), "warn")
    self.assertEqual(worst(["warn", "unknown"]), "unknown")
    self.assertEqual(worst(["unknown", "crit"]), "crit")
    self.assertEqual(worst([]), "unknown")          # rien mesuré n'est pas « ok »
def test_make_check_shape(self):
    self.assertEqual(make_check("ok", 1, "d", 10), {"status": "ok", "value": 1, "detail": "d", "checked_at": 10})
def test_make_check_rejects_bad_status(self): ...   # ValueError sur "fine"
def test_parse_defaults(self):
    t = '# c\nSPACE_WARN_PCT=80\nFRESHNESS_MAX_DAYS_photos="30"\n\nBAD LINE\n'
    self.assertEqual(parse_defaults(t), {"SPACE_WARN_PCT": "80", "FRESHNESS_MAX_DAYS_photos": "30"})
def test_load_config_defaults_and_override(self):
    c = load_config("SPACE_WARN_PCT=80\n")
    self.assertEqual(c["SPACE_WARN_PCT"], 80); self.assertEqual(c["SPACE_CRIT_PCT"], 95)
def test_load_config_none_gives_defaults(self): ...
def test_load_config_bad_int_keeps_default(self): ...   # SPACE_WARN_PCT=abc -> 85
```

- [ ] **Étape 3 : lancer** `sh test/unit_python.sh` → FAIL (`nas_health` introuvable).
- [ ] **Étape 4 : implémenter** dans `scripts/nas_health.py` (docstring de module : rôle, chemin de l'état, renvoi à la spec). `load_config` convertit en `int` les clés dont la valeur par défaut est un `int` et celles en `FRESHNESS_MAX_DAYS_*`.
- [ ] **Étape 5 : lancer** → `OK`. **Commit** `feat(health): socle du collecteur et fixtures capturées`.

### Tâche 5 : RAID et scrub

**Files :**
- Modify : `scripts/nas_health.py`
- Create : `test/test_nas_health_raid.py`

**Interfaces :**
- Consumes : `make_check`, fixtures `mdstat_clean.txt`, `dmesg_boot.txt`.
- Produces : `parse_mdstat`, `eval_raid`, `parse_dmesg_check_done`, `update_scrub_memo`, `eval_scrub`.

- [ ] **Étape 1 : tests** (cas de panne fabriqués à partir de `mdstat_clean.txt` par remplacement de texte) :

```python
def test_clean(self):        # fixture -> state "clean", map "UUUU", devices [4,4]; eval -> ok
def test_degraded(self):     # "[4/3] [UUU_]" -> state "degraded"; eval -> crit
def test_missing(self):      # mdstat sans md0 -> parse None; eval -> crit, state "missing"
def test_inactive(self):     # "md0 : inactive sdb1[1]..." -> state "inactive"; eval -> crit
def test_recovery(self):     # ligne "[==>....]  recovery = 12.6% ..." -> "syncing", progress "12.6%"; warn
def test_check_running_is_ok(self):   # action "check" (scrub) -> ok, action exposée
def test_mismatch(self):     # eval_raid(clean, 8, now) -> warn
def test_mismatch_unreadable_is_unknown(self):  # eval_raid(clean, None, now) -> unknown
def test_mdstat_unreadable(self):  # parse_mdstat("") -> None ET eval_raid appelé avec md=None
                                   # depuis collect si la LECTURE a échoué -> voir T10 (unknown, pas crit)
def test_dmesg_check_done(self):
    d = "[ 1000.5] md: data-check of RAID array md0\n[ 9000.0] md: md0: data-check done.\n"
    self.assertEqual(parse_dmesg_check_done(d, btime=1_700_000_000), 1_700_009_000)
def test_dmesg_interrupted_not_counted(self):  # "md0: data-check interrupted." -> None
def test_scrub_transition_recorded(self):
    m = update_scrub_memo(None, "check", "none", None, 100)
    m = update_scrub_memo(m, "idle", "check", None, 200)
    self.assertEqual(m["last_completed"], 200); self.assertFalse(m["in_check"])
def test_scrub_idle_check_without_seen_run_not_recorded(self):  # idle/check au 1er passage -> None
def test_scrub_dmesg_newer_wins(self): ...     # dmesg_done > last_completed -> retenu
def test_eval_scrub_recent_ok(self): ...       # last_completed il y a 10 j -> ok
def test_eval_scrub_old_warn(self): ...        # il y a 41 j -> warn
def test_eval_scrub_never_short_observation_unknown(self): ...  # observing_since il y a 5 j -> unknown
def test_eval_scrub_never_long_observation_warn(self): ...      # observing_since il y a 41 j -> warn
```

- [ ] **Étape 2 : lancer** → FAIL (noms absents).
- [ ] **Étape 3 : implémenter.** `parse_mdstat` lit le bloc de `array` jusqu'à la ligne vide : état (`active`/`inactive`), `[n/m]`, `[U_]`, action parmi `resync|recovery|reshape|check|repair` et pourcentage. `update_scrub_memo` ne modifie pas son argument (renvoie un nouveau dict ; `observing_since` = `now` au premier appel).
- [ ] **Étape 4 : lancer** → `OK`. **Commit** `feat(health): contrôles raid et scrub`.

### Tâche 6 : SMART (ligne de base, veille) et smartd

**Files :**
- Modify : `scripts/nas_health.py`
- Create : `test/test_nas_health_smart.py`

**Interfaces :**
- Consumes : fixture `smartctl_sda.txt`.
- Produces : `parse_smartctl`, `eval_smart`, `eval_smartd`.

`parse_smartctl` renvoie `None` sur texte vide/`None`, `{"standby": True}` si la sortie contient `Device is in STANDBY mode`, sinon `{"standby": False, "health": "PASSED"|"FAILED"|None, "attrs": {id: raw_int}}` — `raw` = premier entier de la 10ᵉ colonne de la table d'attributs (la température vaut `26 (Min/Max 18/40)`). Température = attribut 194, sinon 190.

- [ ] **Étape 1 : tests**

```python
def test_parse_fixture(self):       # health PASSED, attrs contient 5, 9, 194/190, 197, 198, 199
def test_temp_with_minmax(self):    # ligne 194 "... 26 (Min/Max 18/40)" -> 26
def test_standby(self):             # "Device is in STANDBY mode, exit(2)" -> {"standby": True}
def test_empty_is_none(self):       # parse_smartctl("") is None
def test_failed_is_crit(self):      # "SMART overall-health self-assessment test result: FAILED!" -> crit
def test_pending_warn(self):        # 197 raw 1 -> warn
def test_offline_unc_warn(self):    # 198 raw 2 -> warn
def test_first_reading_sets_baseline_ok(self):
    chk, base = eval_smart(parsed, None, None, now, 86400)
    self.assertEqual(chk["status"], "ok"); self.assertEqual(base, {"5": r5, "199": r199})
def test_realloc_above_baseline_warn(self):   # base 5:0, courant 5:3 -> warn, base inchangée
def test_crc_above_baseline_warn(self):       # idem 199
def test_equal_to_baseline_ok(self): ...
def test_standby_reuses_prev(self):  # parsed standby, prev check vieux de 2 h -> prev renvoyé tel quel (même checked_at)
def test_standby_stale_unknown(self):  # prev vieux de 25 h -> unknown
def test_standby_no_prev_unknown(self): ...
def test_unreadable_unknown(self):   # parsed None -> unknown
def test_health_missing_unknown(self):  # attrs présents mais ligne de verdict absente -> unknown
def test_smartd(self):  # True -> ok ; False -> warn ; None -> unknown
```

- [ ] **Étape 2 : lancer** → FAIL.
- [ ] **Étape 3 : implémenter** (`value` selon la forme en tête du plan ; clés de base en chaînes `"5"`, `"199"` pour survivre au JSON).
- [ ] **Étape 4 : lancer** → `OK`. **Commit** `feat(health): SMART avec ligne de base et disques en veille`.

### Tâche 7 : Espace, systèmes de fichiers, erreurs ATA, horloge, notify

**Files :**
- Modify : `scripts/nas_health.py`
- Create : `test/test_nas_health_system.py`

**Interfaces :**
- Consumes : fixtures `mounts.txt`, `tune2fs_md0.txt`, `dmesg_boot.txt`.
- Produces : `parse_mounts`, `eval_space`, `parse_tune2fs_errors`, `eval_filesystems`, `count_ata_errors`, `eval_ata`, `eval_clock`, `parse_notify_conf`, `eval_notify`.

`eval_space(mount, mounts, st, …)` : `st` est un `os.statvfs_result` (ou un objet ayant `f_frsize, f_blocks, f_bfree, f_bavail`) ou `None`. Pourcentage comme `df` : `ceil(used * 100 / (used + avail))`, `used = blocks - bfree`.

- [ ] **Étape 1 : tests**

```python
def test_space_levels(self):       # 22 % ok, 85 % warn, 95 % crit (statvfs factice)
def test_space_unmounted_is_unknown(self):   # "/srv/data" absent de mounts -> unknown, detail "non monté"
def test_space_statvfs_none_unknown(self): ...
def test_mounts_fixture(self):     # "/" -> device "/dev/sda1", "rw" in options ; "/srv/data" -> "/dev/md0"
def test_filesystems_ok(self):     # deux montages rw, erreurs 0 -> ok
def test_filesystems_ro_crit(self):   # options "ro,noatime" sur "/" -> crit
def test_filesystems_missing_mount_is_crit(self):  # "/srv/data" requis et absent -> crit
def test_filesystems_errors_warn(self):  # errors {"/srv/data": 3} -> warn
def test_filesystems_errors_unreadable_unknown(self):  # errors {"/": None} -> unknown
def test_tune2fs_no_error_line_is_zero(self):  # fixture sans "FS Error count" -> 0
def test_tune2fs_error_count(self):  # ajout "FS Error count:           3" -> 3
def test_tune2fs_garbage_none(self):  # "tune2fs: Bad magic number" -> None
def test_ata_count(self):          # fixture -> 0 ; + "ata3.00: exception Emask 0x0" + "blk_update_request: I/O error, dev sdc" -> 2
def test_ata_eval(self):           # 0 ok, 2 warn, None unknown
def test_clock(self):              # 2026-11-28 + ntp True -> ok ; 1970 -> crit ; ntp False -> warn ; ntp None -> unknown
def test_notify(self):             # 'DISCORD_WEBHOOK="https://x"' -> ok ; 'DISCORD_WEBHOOK=""' -> warn ; None -> warn
```

- [ ] **Étape 2 : lancer** → FAIL. **Étape 3 : implémenter.** **Étape 4 : lancer** → `OK`.
- [ ] **Étape 5 : commit** `feat(health): espace, systèmes de fichiers, ATA, horloge, notify`.

---

- [x] Lot 3 : collecteur, deuxième moitié et exécution

> **Reports de la revue du Lot 2 (2026-11-28)** — à intégrer :
> - **T10, `Probes.smartctl`** : code retour bitmask. Passer le texte si rc vaut 2 (veille) ou ne porte que les bits 3 à 7 ; `None` si bit 0 ou 1, ou timeout. Même règle « `None` sur timeout ou rc ≠ 0 » pour `tune2fs`, mdstat, mounts (une sortie tronquée ne doit jamais atteindre les fonctions pures).
> - **T10, scrub** : `last_sync_action` vient de sysfs `md/last_sync_action` (`none` après boot), jamais du `state.json` précédent ; passer aussi `parse_dmesg_check_interrupted(...)` en `dmesg_interrupted` à `update_scrub_memo`.
> - **T14** : vérifier que le périphérique monté sur `DATA_MOUNT` est bien `DATA_DEVICE` (aujourd'hui ni `eval_space` ni `eval_filesystems` ne le comparent).
> - **T11/T12** : `smart.<dev>.value.health` peut valoir `null`, et `realloc`/`pending`/`offline_unc`/`crc` aussi ; le webui et `ha-monitoring.yaml` doivent le tolérer.

### Tâche 8 : Réplication (journal, rotation, projection)

**Files :**
- Modify : `scripts/nas_health.py`
- Create : `test/test_nas_health_replication.py`

**Interfaces :**
- Consumes : fixture `repliquer.log`.
- Produces : `parse_human_size`, `parse_replication_log`, `read_rotated_logs`, `project_days_to_full`, `eval_replication`.

Ligne de succès, regex exacte : `^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) depot restic de pugin\.ovh replique : (\d+) instantanes, (\S+)$` (heure locale, `time.mktime`). Projection : moindres carrés sur les points de la fenêtre ; `None` si moins de 3 points ou s'ils couvrent moins de 2 jours ; `math.inf` si la pente est ≤ 0.

- [ ] **Étape 1 : tests**

```python
def test_human_size(self):   # "30G" -> 30*2**30 ; "1.5T" ; "512M" ; "4.0K" ; "0" -> 0 ; "12" -> 12
def test_parse_fixture(self):  # entrées non vides, la dernière = (epoch du 2026-11-28 05:34:17, 38, 30*2**30)
def test_parse_ignores_failures(self):  # ligne "... ECHEC: le tirage rsync a echoue" ignorée
def test_parse_none(self):   # None -> None ; "" -> []
def test_read_rotated_logs_includes_gz(self):
    # tmpdir : base vide, base.1.gz contient une ligne de succès -> texte retourné la contient,
    # et l'ordre est .1.gz, .1, base
def test_read_rotated_logs_none_when_nothing(self): ...
def test_projection_growth(self):  # +1 Gio/j, 10 Gio libres -> ~10.0 j (assertAlmostEqual, places=1)
def test_projection_flat_inf(self): ...
def test_projection_insufficient(self):  # 2 points -> None ; 3 points sur 1 j -> None
def test_replication_fresh_ok(self):    # dernier succès il y a 2 h, projection 400 j -> ok
def test_replication_stale_crit(self):  # il y a 37 h -> crit
def test_replication_never_crit(self):  # entries [] -> crit "aucun succès"
def test_replication_log_unreadable_unknown(self):  # entries None -> unknown
def test_replication_projection_warn(self):  # frais, projection 30 j -> warn
def test_replication_projection_unknown(self):  # frais, données insuffisantes -> unknown
def test_replication_value(self):  # value contient "last_success", "snapshots", "size", "days_to_full"
```

- [ ] **Étape 2 : lancer** → FAIL. **Étape 3 : implémenter** (`gzip` de la bibliothèque standard pour `.gz`). **Étape 4 : lancer** → `OK`.
- [ ] **Étape 5 : commit** `feat(health): réplication et projection de remplissage`.

### Tâche 9 : Fraîcheur, sauvegarde rootfs, dérive

**Files :**
- Modify : `scripts/nas_health.py`
- Create : `test/test_nas_health_misc.py`

**Interfaces :**
- Produces : `newest_mtime`, `eval_freshness`, `parse_rootfs_log`, `eval_rootfs_backup`, `parse_manifest`, `eval_drift`.

Format du journal rootfs (produit en Tâche 14) : `YYYY-MM-DD HH:MM:SS OK <archive> <taille>` ou `YYYY-MM-DD HH:MM:SS ECHEC: <raison>`.
Format du manifeste (produit en Tâche 16) :

```
commit <sha40>
dirty 0|1
<sha256>  <chemin absolu sur le NAS>
```

- [ ] **Étape 1 : tests**

```python
def test_newest_mtime(self):  # tmpdir avec a/b/f (mtime 100) et g (mtime 300) via os.utime -> 300
def test_newest_mtime_empty_dir(self):  # -> None
def test_newest_mtime_no_symlink_follow(self):  # lien vers un fichier récent hors arbre : ignoré
def test_newest_mtime_missing(self):  # chemin absent -> None
def test_freshness(self):  # mtime + seuil None -> ok ; seuil 30 et mtime il y a 40 j -> warn ; mtime None -> unknown
def test_rootfs_log(self):  # deux OK puis un ECHEC -> epoch du dernier OK
def test_rootfs_eval(self):  # 3 j ok ; 9 j warn ; None -> warn "aucune sauvegarde"
def test_manifest_parse(self):  # commit, dirty True, 2 fichiers
def test_manifest_garbage_none(self): ...
def test_drift_ok(self): ...
def test_drift_changed_warn(self):  # sha différent -> warn, detail nomme le fichier
def test_drift_missing_file_warn(self):  # actual[path] None -> warn
def test_drift_no_manifest_unknown(self): ...
def test_drift_dirty_tree_detail(self):  # dirty True, fichiers conformes -> ok, detail "arbre sale au déploiement"
```

- [ ] **Étape 2 : lancer** → FAIL. **Étape 3 : implémenter.** `newest_mtime` : `os.scandir` récursif, `follow_symlinks=False`, `OSError` ignorées entrée par entrée. **Étape 4 : lancer** → `OK`.
- [ ] **Étape 5 : commit** `feat(health): fraîcheur, sauvegarde rootfs, dérive du déploiement`.

### Tâche 10 : `collect()`, sondes, `main()` et cron

**Files :**
- Modify : `scripts/nas_health.py`
- Create : `test/test_nas_health_collect.py`, `scripts/nas/nas-health.cron`, `scripts/nas/nas-health.default`

**Interfaces :**
- Consumes : toutes les fonctions `parse_*`/`eval_*` des tâches 4 à 9.
- Produces : `Probes`, `collect`, `write_state_atomic`, `main` ; noms de contrôles : `raid`, `scrub`, `smart.<dev>`, `smartd`, `space./`, `space./srv/data`, `replication.pugin`, `freshness.<dossier>`, `rootfs_backup`, `filesystems`, `ata_errors`, `clock`, `notify_config`, `drift`.

Méthodes de `Probes` (chacune renvoie le texte/valeur brute, ou lève) : `mdstat()`, `sync_action()`, `last_sync_action()`, `mismatch_cnt()`, `dmesg()`, `btime()`, `smartctl(dev)`, `smartd_running()`, `ntp_running()`, `mounts()`, `statvfs(mount)`, `tune2fs(device)`, `replication_log()`, `notify_conf()`, `rootfs_log()`, `manifest()`, `sha256(path)`, `top_dirs()` (dossiers non cachés de 1er niveau de `DATA_MOUNT`), `newest_mtime(path)`. Sous-processus : `subprocess.run(..., timeout=60, capture_output=True, text=True)`, commande `smartctl -n standby -H -A /dev/<dev>`. Chemins : `/var/log/repliquer-pugin.log` (via `read_rotated_logs`), `/var/log/backup-rootfs.log`, `/etc/restic/notify.conf`, `/var/lib/nas-health/manifest`.

Règles de `collect` :
- Chaque contrôle est calculé dans son propre `try` ; toute exception → `make_check("unknown", None, f"{type(e).__name__}: {e}", now)`.
- Une lecture de `/proc/mdstat` qui **échoue** donne `raid` `unknown` ; une lecture réussie sans `md0` donne `crit`.
- Contrôles coûteux (`smart.*`, `freshness.*`) : réutilisés tels quels depuis `prev` si `now - checked_at < EXPENSIVE_PERIOD_S` et `force` faux.
- `memo.smart_baseline` vidé si `rebaseline_smart` (qui implique `force`).
- `status` = `worst` de tous les contrôles ; `version` = 1 ; `generated_at` = `now`.

- [ ] **Étape 1 : tests** avec une classe `FakeProbes` construite sur les fixtures :

```python
def test_all_ok_from_fixtures(self):  # tous les contrôles présents, status "ok" (scrub : memo avec last_completed récent)
def test_probe_exception_gives_unknown_others_intact(self):
    p = FakeProbes(); p.smartctl = lambda dev: (_ for _ in ()).throw(subprocess.TimeoutExpired("smartctl", 60))
    s = collect(None, p, load_config(None), NOW, force=True)
    self.assertEqual(s["checks"]["smart.sda"]["status"], "unknown")
    self.assertIn("TimeoutExpired", s["checks"]["smart.sda"]["detail"])
    self.assertEqual(s["checks"]["raid"]["status"], "ok")
def test_mdstat_read_failure_unknown_not_crit(self): ...
def test_expensive_reused_within_period(self):  # prev smart.sda checked_at = NOW-600 -> même dict, smartctl non appelé
def test_expensive_refreshed_after_period(self):  # NOW-4000 -> rappelé
def test_force_refreshes(self): ...
def test_rebaseline_clears_baseline(self):  # prev baseline 5:0, courant 5:3 -> avec rebaseline : ok et base 5:3
def test_baseline_persists_across_runs(self):  # base créée au 1er collect, retrouvée dans memo du 2e
def test_freshness_per_top_dir(self):  # top_dirs ["pugin","photos"] -> freshness.pugin et freshness.photos ;
                                       # FRESHNESS_MAX_DAYS_photos=30 appliqué
def test_corrupt_previous_state_is_ignored(self):  # main() avec state.json = '{"vers' -> écrit un état valide, code 0
def test_write_state_atomic(self):  # tmpdir : fichier final JSON valide, aucun fichier temporaire restant
def test_global_status_worst(self): ...
```

- [ ] **Étape 2 : lancer** → FAIL. **Étape 3 : implémenter.** `main(argv)` : options `--state` (défaut `/var/lib/nas-health/state.json`), `--config` (défaut `/etc/default/nas-health`), `--force`, `--rebaseline-smart` ; lit l'état précédent (JSON invalide ou absent → `None`), crée le répertoire en `0755`, écrit, sort en 0 même si le statut est crit (c'est une donnée) ; sort en 1 seulement si l'écriture échoue.
- [ ] **Étape 4 : écrire `scripts/nas/nas-health.cron`** :

```
# Collecteur de santé du NAS. Voir scripts/nas_health.py dans le dépôt.
SHELL=/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
*/5 * * * * root nice -n 19 ionice -c3 /usr/local/sbin/nas-health >> /var/log/nas-health.log 2>&1
```

et `scripts/nas/nas-health.default` : chaque clé de `DEFAULTS` en commentaire avec sa valeur par défaut, plus un exemple commenté `#FRESHNESS_MAX_DAYS_pugin=2`.
- [ ] **Étape 5 : lancer** `sh test/unit_python.sh` → `OK` ; mesurer la durée d'un `collect` sur fixtures (doit rester < 1 s, la part coûteuse étant `smartctl` et le parcours).
- [ ] **Étape 6 : commit** `feat(health): collect, sondes, main et cron`.

---

- [x] Lot 4 : API, page et documentation de la santé

> **Reports de la revue du Lot 3 (2026-11-28)** — à intégrer :
> - **T11/T12** : `replication.pugin.value.days_to_full` peut valoir `null` (pente ≤ 0, JSON strict sans `inf`) ; un contrôle `freshness` sans suffixe existe quand `/srv/data` n'est pas monté ou que `top_dirs` échoue.
> - **T13** : documenter `lost+found` et les dossiers cachés exclus de la fraîcheur, le verrou `flock -n /run/nas-health.lock` du cron, la ligne de `nas-health.log` écrite seulement au changement de statut global, et qu'un `unknown` n'est jamais réutilisé comme contrôle coûteux.
> - Écarté : un disque en veille relance `smartctl -n standby` toutes les 5 min (sans réveil).

### Tâche 11 : `/api/status` sert l'état du collecteur

**Files :**
- Modify : `scripts/webui.py` (supprimer `get_raid_status`, `get_smart`, `_SMART_CACHE`, `_SMART_TTL`, `get_last_backup` ; `do_GET` de `/api/status`)
- Create : `test/test_webui.py`

**Interfaces :**
- Consumes : forme de `state.json` (Tâche 10).
- Produces :
  - `HEALTH_STATE = "/var/lib/nas-health/state.json"`, `STATE_MAX_AGE = 900`, `FUTURE_TOLERANCE = 60`
  - `load_health(text: str | None, now: int) -> dict` → `{"status", "age", "checks"}` ; `status = "unknown"` si texte absent, JSON invalide, `age > STATE_MAX_AGE` ou `generated_at > now + FUTURE_TOLERANCE` (les `checks` éventuels restent fournis, pour la page).
  - `legacy_raid(health: dict) -> str` : `clean`→`OK`, `degraded`/`inactive`→`DEGRADED`, `syncing`→`SYNCING`, `missing`→`MISSING`, contrôle absent/`unknown` ou état périmé→`UNKNOWN`.
  - `legacy_smart(health: dict, devices: list[str]) -> list[dict]` : une entrée par disque `{"dev","health","temp","hours","realloc","pending","offline_unc","crc"}` ; `health` = `OK` (PASSED), `FAIL` (FAILED), `?` sinon ; si l'état est périmé ou le contrôle `unknown` : `health "?"` et `temp ""` (pas de température périmée présentée comme actuelle). Valeurs en chaînes, comme avant.
  - `api_payload(live: dict, health: dict) -> dict` : `live` porte `uptime, temps, fan, load, memory, services` ; ajoute `raid`, `smart`, `disks` (depuis `space.*`), `last_backup` (depuis `rootfs_backup`), `health`.

- [ ] **Étape 1 : tests** (import de `webui` comme module ; `live` factice) :

```python
LEGACY = {"uptime", "temps", "fan", "load", "memory", "raid", "smart", "services"}
def test_payload_keeps_legacy_keys(self):  # LEGACY <= set(api_payload(live, h)) ; + "health", "disks", "last_backup"
def test_smart_entries_keep_dev_health_temp(self):  # 4 entrées, int(temp) fonctionne pour un état frais
def test_load_health_fresh(self):  # status de l'état, age = now - generated_at
def test_load_health_missing_is_unknown(self): ...
def test_load_health_corrupt_is_unknown(self):  # '{"vers' -> unknown, pas d'exception
def test_load_health_stale_is_unknown(self):  # age 901 -> unknown
def test_load_health_future_is_unknown(self):  # generated_at = now + 3600 -> unknown
def test_legacy_raid_mapping(self):  # les cinq états + périmé -> UNKNOWN
def test_stale_smart_has_no_temp(self):  # périmé -> health "?", temp ""
```

- [ ] **Étape 2 : lancer** → FAIL. **Étape 3 : implémenter** ; `do_GET` lit `HEALTH_STATE` (erreur de lecture → `None`), appelle `api_payload`. La page HTML qui utilisait `get_raid_status`/`get_smart`/`get_last_backup` lit désormais `legacy_raid`, `legacy_smart` et le contrôle `raid` (`value.progress`) pour la barre de progression.
- [ ] **Étape 4 : lancer** → `OK` ; `python3 -B scripts/webui.py --port 18080 --bind 127.0.0.1` en arrière-plan, `curl -s 127.0.0.1:18080/api/status | python3 -m json.tool | head -30` → JSON avec `health.status = "unknown"` (pas d'état sur la machine de dev), aucun 500 ; `curl -s 127.0.0.1:18080/ | head -5` → HTML. Arrêter le serveur.
- [ ] **Étape 5 : commit** `feat(webui): /api/status sert l'état du collecteur`.

### Tâche 12 : Bandeau de synthèse et liste des contrôles non `ok`

**Files :**
- Modify : `scripts/webui.py` (`render_page`)
- Modify : `test/test_webui.py`

**Interfaces :**
- Produces : `health_banner_html(health: dict) -> str`.

- [ ] **Étape 1 : tests**

```python
def test_banner_ok(self):  # status ok -> contient "OK", aucune ligne de contrôle
def test_banner_lists_non_ok_sorted_by_severity(self):  # crit avant unknown avant warn ; noms et details présents
def test_banner_escapes_detail(self):  # detail "<script>" -> "&lt;script&gt;"
def test_banner_unknown_state_says_why(self):  # état absent -> "état du collecteur absent ou périmé"
```

- [ ] **Étape 2 : lancer** → FAIL. **Étape 3 : implémenter** (couleurs reprises de celles de la page existante ; un bloc en haut de `render_page`). **Étape 4 : lancer** → `OK`.
- [ ] **Étape 5 : commit** `feat(webui): bandeau de santé`.

### Tâche 13 : README « Santé du NAS »

**Files :**
- Modify : `README.md` (nouvelle section avant `## Troubleshooting`, et `## Repository Files`)

- [ ] **Étape 1 : rédiger** : rôle du collecteur et sa période, tableau des contrôles et seuils (repris de la spec, valeurs par défaut), `/etc/default/nas-health`, chemin et forme de `state.json`, clé `health` de `/api/status`, sens de `unknown`, ordre de gravité, réinitialisation de la ligne de base SMART (`nas-health --rebaseline-smart`), `unknown` attendu sur `scrub` jusqu'au premier `checkarray` observé. Citer `scripts/nas_health.py`, `scripts/nas/nas-health.cron`, `scripts/nas/nas-health.default`.
- [ ] **Étape 2 : lancer** `bash test/host_checks.sh` → porte 5 verte (tous les chemins cités existent).
- [ ] **Étape 3 : commit** `docs: section Santé du NAS`.

---

- [x] Lot 5 : pouvoir reconstruire (sauvegarde rootfs, import, déploiement) et mise en service — Tâches 14-18 faites (mise en service terminée le 2026-11-29)

> **Reports de la revue du Lot 4 (2026-11-28)** :
> - **Décision de Mae** : `legacy_smart` ne sert plus `temp` d'un relevé de plus de `SMART_TEMP_MAX_AGE = 4500` s (75 min), daté du futur ou mal typé ; un disque en veille a donc une température vide.
> - **`ha-monitoring.yaml`** (non suivi) : `temp ""` donne 0 °C via `| int` ; ajouter un `default`/`availability_template` — à proposer à Mae, fichier hors dépôt.
>   **Corrigé le 2026-11-29** : symptôme réel (HA récent) = erreur de gabarit toutes les 30 s, le `int` de HA levant sur `""` sans défaut (pas 0 °C). `value_template` en `int(none)` + `availability: … | is_number` sur les 4 capteurs ; fichier désormais suivi, test structurel `test/test_ha_monitoring.py` (porte 6), qui mord sur 3 mutations.

> **Reports de la revue du Lot 5 (2026-11-28)** — non bloquants :
> - `deploy.sh` : `flock` sans délai devant `nas-health` (prévoir `flock -w 300`) ; un `.deploy-tmp` peut rester en cas d'échec de `chmod`/`mv` (déploiement à mi-chemin, signalé par `drift`) ; pas de test du cœur d'écriture (faux `ssh` local sous un `DEPLOY_ROOT`).
> - `deploy.sh` : seule une alerte est affichée quand des fichiers de `fan-control` ou de `smartd` changent ; ~~relance automatique à trancher~~ → **Mae a choisi la relance automatique** (2026-11-28) : `daemon_restarts` (testée), relances restantes rappelées par `die`. Le NAS est sous sysvinit (vérifié : PID 1 `init`, pas de `systemctl`) ; `test/run_tests.sh` section 6 appelle encore `systemctl` → à corriger.
> - `backup-rootfs.sh` : `nice`/`ionice` portent sur `gzip` seul, pas sur `tar` (lettre du plan) ; `du -sh` en locale française donne `1,2G`, refusé par `parse_human_size` (sans effet sous cron).
> - `unit_repliquer.sh` : chemins « aucun instantané » et `REMOTE` vide non testés.

### Tâche 14 : `backup-rootfs.sh` réécrit

**Files :**
- Create : `scripts/nas/backup-rootfs.sh`, `scripts/nas/backup-rootfs.cron`, `test/unit_backup_rootfs.sh`

**Interfaces :**
- Produces : journal `/var/log/backup-rootfs.log` au format lu par `parse_rootfs_log` (Tâche 9) ; fonctions exposées quand `BACKUP_ROOTFS_LIB=1` (motif de `fan-control.sh`) :
  - `dest_on_md0 <mounts_file> <mountpoint> <device>` → code 0 si `<device>` est monté sur `<mountpoint>` dans le fichier ;
  - `archives_to_prune <dir> <keep>` → imprime, une par ligne, les `rootfs-*.tar.gz` à supprimer (les plus anciennes au-delà de `keep`, tri sur le nom horodaté) ;
  - `log_line <OK|ECHEC> <message>` → imprime `YYYY-MM-DD HH:MM:SS OK …` ou `… ECHEC: …`.

Comportement (bash, `set -euo pipefail`) : verrou `flock -n` ; refuse (ligne `ECHEC`, sortie 1) si `/dev/md0` n'est pas monté sur `/srv/data` ; `DEST=/srv/data/.nas-rootfs`, créé puis **à chaque passage** `chown root:root` + `chmod 0700` ; archive `rootfs-YYYYmmdd-HHMMSS.tar.gz` écrite en `.partial` puis renommée ; `tar --one-file-system --numeric-owner --xattrs --acls -cpf - --exclude=./swapfile --exclude='./tmp/*' --exclude='./var/tmp/*' --exclude='./mnt/*' --exclude='./var/cache/apt/archives/*.deb' -C / . | nice -n 19 ionice -c3 gzip -1` (code 1 de tar = « fichier modifié pendant la lecture » toléré, ≥ 2 = échec) ; `gzip -t` sur le résultat ; 4 archives conservées ; en cas d'échec, `.partial` supprimé. Pas de notification (spec 2). Cron : `30 3 * * 3 root /usr/local/sbin/backup-rootfs.sh >> /var/log/backup-rootfs.log 2>&1` (mercredi, loin du scrub du 1er dimanche et de la réplication de 5 h 30).

- [x] **Étape 1 : écrire `test/unit_backup_rootfs.sh`** (`#!/bin/sh`, compteurs `PASS`/`FAIL` comme `unit_fan_control.sh`, fonctions appelées via `bash -c 'BACKUP_ROOTFS_LIB=1 . scripts/nas/backup-rootfs.sh; …'`, fichiers dans `mktemp -d`) :
  - `test_dest_not_on_md0_refused` : mounts sans `/dev/md0 /srv/data` → code ≠ 0 ;
  - mounts avec `/dev/md0 /srv/data ext4 rw 0 0` → code 0 ; `/dev/sdd1 /srv/data …` → ≠ 0 (le piège de l'ancien script) ;
  - 6 archives `rootfs-2026110{1..6}-033000.tar.gz` + un fichier `notes.txt` → `archives_to_prune dir 4` imprime exactement les deux plus anciennes, jamais `notes.txt` ;
  - 3 archives → n'imprime rien ;
  - `log_line OK "rootfs-x.tar.gz 1.2G"` correspond à `^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8} OK rootfs-x.tar.gz 1.2G$` ;
  - contrat : la sortie de `log_line OK …` passée à `python3 -B -c 'import sys; sys.path.insert(0,"scripts"); import nas_health; print(nas_health.parse_rootfs_log(sys.stdin.read()))'` n'est pas `None`.
- [x] **Étape 2 : lancer** `sh test/unit_backup_rootfs.sh` → FAIL (script absent).
- [x] **Étape 3 : écrire le script et le cron.** **Étape 4 : lancer** → vert ; `bash test/host_checks.sh --strict` → vert.
- [x] **Étape 5 : commit** `feat(nas): backup-rootfs réécrit (destination vérifiée sur md0, 0700, 4 archives)`.

### Tâche 15 : Import de `notify.sh`, `repliquer-pugin` et de son cron

**Files :**
- Create : `scripts/nas/notify.sh`, `scripts/nas/repliquer-pugin`, `scripts/nas/repliquer-pugin.cron`, `test/unit_repliquer.sh`
- Modify : `test/host_checks.sh` (`SH_FILES` : ajouter `'scripts/nas/repliquer-pugin'`, sans extension)

**Interfaces :**
- Consumes : `nas_health.parse_replication_log` (contrat).
- Produces : config non suivie lue par `repliquer-pugin` : `$CONF/remote` contenant `REMOTE=<compte>@<hôte>:` (sur le NAS : `REMOTE=replication@pugin.ovh:`).

- [x] **Étape 1 : récupérer les originaux** (`scp root@192.168.1.27:/usr/local/bin/notify.sh …`, idem `/usr/local/sbin/repliquer-pugin`, `/etc/cron.d/repliquer-pugin`) dans un répertoire du scratchpad ; `diff` après nettoyage pour que la revue voie l'écart.
- [x] **Étape 2 : écrire `test/unit_repliquer.sh`** — `PATH` préfixé d'un répertoire temporaire contenant un faux `rsync` (crée `$DEST/config` non vide et `$DEST/snapshots/a`, `b`) ; lance `REPLICATION_CONF=$tmp/conf REPLICATION_DEST=$tmp/dest NOTIFY=/bin/true sh scripts/nas/repliquer-pugin` avec `$tmp/conf/remote` = `REMOTE=user@example.invalid:` ; vérifie : code 0 ; la dernière ligne donne une entrée via `parse_replication_log` avec 2 instantanés. Cas d'échec : sans fichier `remote` → code ≠ 0, ligne contenant `ECHEC`, aucune ligne de succès ; faux `rsync` qui ne crée rien → `ECHEC … config absent`.
- [x] **Étape 3 : lancer** → FAIL.
- [x] **Étape 4 : écrire les fichiers.** `repliquer-pugin` : `DEST="${REPLICATION_DEST:-/srv/data/pugin/restic-depot}"`, `CONF="${REPLICATION_CONF:-/etc/restic-replication}"`, `NOTIFY="${NOTIFY:-/usr/local/bin/notify.sh}"` ; `. "$CONF/remote"` après test de lisibilité (sinon `echec "config $CONF/remote absente"`) ; `rsync … "$REMOTE" "$DEST/"`. **Ligne de succès identique, octet pour octet.** Commentaires d'origine conservés. `notify.sh` : copie conforme. Cron : copie conforme (le commentaire `Ecrit par nas-replication-install.sh` devient `Source : scripts/nas/repliquer-pugin.cron du dépôt`).
- [x] **Étape 5 : lancer** `sh test/unit_repliquer.sh` → vert ; `bash test/host_checks.sh && bash test/host_checks.sh --strict` → vert (porte 8 incluse).
- [x] **Étape 6 : commit** `feat(nas): importe notify.sh et repliquer-pugin (cible distante en config non suivie)`.

### Tâche 16 : `scripts/deploy.sh` et sa table

**Files :**
- Create : `scripts/deploy.sh`, `scripts/nas/deploy.manifest`, `test/unit_deploy.sh`

**Interfaces :**
- Consumes : `nas_health.parse_manifest` (contrat), `nas-health --force`, `nas-health --rebaseline-smart`.
- Produces : `/var/lib/nas-health/manifest` sur le NAS ; fonctions exposées quand `DEPLOY_LIB=1` :
  - `read_table <fichier>` → lignes `src dest mode once` valides (commentaires et vides ignorés) ;
  - `build_manifest <fichier_table>` → imprime le manifeste (format de la Tâche 9), sans les entrées `once`.

Table `scripts/nas/deploy.manifest` (colonnes : source, destination, mode, `once` = installé seulement si absent) :

```
scripts/webui.py                  /usr/local/bin/nas-dashboard.py   0755
scripts/fan-control.sh            /usr/local/bin/fan-control.sh     0755
scripts/fan-control.init          /etc/init.d/fan-control           0755
scripts/fan-control.default       /etc/default/fan-control          0644
scripts/smartd.conf               /etc/smartd.conf                  0644
scripts/nas_health.py             /usr/local/sbin/nas-health        0755
scripts/nas/nas-health.cron       /etc/cron.d/nas-health            0644
scripts/nas/nas-health.default    /etc/default/nas-health           0644 once
scripts/nas/notify.sh             /usr/local/bin/notify.sh          0755
scripts/nas/repliquer-pugin       /usr/local/sbin/repliquer-pugin   0755
scripts/nas/repliquer-pugin.cron  /etc/cron.d/repliquer-pugin       0644
scripts/nas/backup-rootfs.sh      /usr/local/sbin/backup-rootfs.sh  0755
scripts/nas/backup-rootfs.cron    /etc/cron.d/backup-rootfs         0644
```

Usage : `sh scripts/deploy.sh [--dry-run] [--rebaseline-smart] [user@host]` (défaut `root@192.168.1.27`). Depuis la racine du dépôt.
- **Préalables** (refus, code 1, avant toute écriture) : `ssh … test -r /etc/restic-replication/remote` ; `nice`, `ionice`, `flock`, `python3` présents sur le NAS.
- `--dry-run` : pour chaque entrée, `ssh cat dest` comparé par `diff -u` au fichier local, ou « nouveau » ; manifeste qui serait écrit ; **aucune écriture distante**.
- Sinon : répertoire `/root/backup-deploy/<YYYYmmdd-HHMMSS>/` où l'on copie chaque destination qui **diffère** avant de la remplacer ; copie en `dest.deploy-tmp` puis `chmod` + `mv` (atomique) ; entrées `once` sautées si présentes ; `mkdir -p /var/lib/nas-health` ; manifeste écrit ; `service nas-dashboard restart` ; `nas-health --force` (ou `--rebaseline-smart`) ; affiche `health.status` lu sur `/api/status`.
- Relancé sans changement : aucune sauvegarde créée, aucun fichier modifié (idempotent).

- [x] **Étape 1 : écrire `test/unit_deploy.sh`** :
  - chaque `src` de la table est suivi par git (`git ls-files --error-unmatch`) ; destinations uniques ; modes dans `{0644,0755}` ;
  - `read_table` ignore commentaires et lignes vides, rejette (code ≠ 0) une ligne à 2 colonnes ;
  - `build_manifest` : 1ʳᵉ ligne `commit <40 hex>`, 2ᵉ `dirty 0|1`, une ligne par entrée non `once`, sha256 égal à `sha256sum` du fichier local ;
  - contrat : `parse_manifest` sur cette sortie n'est pas `None` et liste `/usr/local/sbin/nas-health`, pas `/etc/default/nas-health`.
- [x] **Étape 2 : lancer** → FAIL. **Étape 3 : écrire `deploy.sh` et la table.** **Étape 4 : lancer** → vert ; `bash test/host_checks.sh && bash test/host_checks.sh --strict` → vert.
- [x] **Étape 5 : `sh scripts/deploy.sh --dry-run`** contre le NAS (lecture seule) : attendu, aucune différence sur `fan-control.*`, `smartd.conf` (identiques d'après la spec) ; `notify.sh` identique ; `repliquer-pugin` et son cron montrent seulement les écarts voulus ; le préalable `remote` échoue tant que le fichier n'existe pas → c'est attendu, le noter.
- [x] **Étape 6 : commit** `feat(deploy): deploy.sh idempotent, dry-run, manifeste`.

### Tâche 17 : README « Restaurer le rootfs » et scripts hors dépôt

**Files :**
- Modify : `README.md`

- [x] **Étape 1 : rédiger « Restaurer le rootfs depuis une archive »** : démarrer sur une clé USB ou un autre disque (NAS ou PC), assembler `md0` en lecture seule (`mdadm --assemble --readonly /dev/md0 …`), monter, choisir l'archive dans `/srv/data/.nas-rootfs/`, `mkfs.ext3` de la partition cible, `tar --numeric-owner --xattrs --acls -xpzf … -C /mnt/cible`, recréer `/swapfile` (`dd`, `mkswap`), vérifier `/etc/fstab` (UUID de la nouvelle partition), recréer les répertoires exclus (`/tmp` en 1777, `/mnt`), redémarrer. Plus : déploiement (`scripts/deploy.sh`, `--dry-run`, préalable `/etc/restic-replication/remote`) et une ligne sur `/root/transfert.sh`, non importé (copie ponctuelle, contient une adresse et un compte distants).
- [x] **Étape 2 :** `bash test/host_checks.sh` → porte 5 verte. **Commit** `docs: restauration du rootfs et déploiement`.

### Tâche 18 : Mise en service sur le NAS (avec le feu vert de Mae à chaque étape)

Écritures sur l'unique copie des données : **chaque étape ci-dessous se fait après accord explicite de Mae.**

- [x] **Étape 1 :** créer `/etc/restic-replication/remote` (`REMOTE=replication@pugin.ovh:`, `0600 root`) — avant tout déploiement de `repliquer-pugin`, sinon la réplication de 5 h 30 échoue.
- [x] **Étape 2 :** `sh scripts/deploy.sh --dry-run`, relu avec Mae ; puis `sh scripts/deploy.sh`. Attendu : `health.status` affiché, `/api/status` contient les clés historiques plus `health`.
- [x] **Étape 3 :** relancer `sh scripts/deploy.sh` → aucune sauvegarde créée dans `/root/backup-deploy/` (idempotence).
- [x] **Étape 4 :** lancer `/usr/local/sbin/backup-rootfs.sh` à la main ; attendu : ligne `OK` dans `/var/log/backup-rootfs.log`, `stat -c '%U:%G %a' /srv/data/.nas-rootfs` = `root:root 700`, `su -s /bin/sh nobody -c 'ls /srv/data/.nas-rootfs'` refusé, `testparm -s 2>/dev/null | grep -iE 'force user|admin users'` vide (sinon arrêt et discussion), `rootfs_backup` passe à `ok` au collecte suivant, `df /` inchangé.
  > **Fait le 2026-11-28** : `OK rootfs-20261128-220517.tar.gz 1.8G` en 15 min 17 s, `root:root 700`, `df /` inchangé, `rootfs_backup` = `ok`. `su nobody` refusé par PAM (test sans valeur) → remplacé par `runuser -u nasdata|nobody ls` : *Permission denied*. testparm **non vide** : `force user = nasdata` (uid 999) sur `[data]` invité ; contenu illisible mais répertoire renommable par un invité (`/srv/data` à nasdata, 755). **Décision de Mae** : `veto files = /.nas-rootfs/` ajouté à `[data]` dans `/etc/samba/smb.conf` (sauvegarde `/root/backup-deploy/smb.conf.20261128-222925`, `service smbd reload`) ; vérifié en invité depuis le PC : invisible, renommage refusé. README aligné (`force user`, `veto files`). smb.conf reste hors dépôt et hors manifeste.
- [x] **Étape 5 :** le lendemain après 5 h 30 : ligne de succès dans `/var/log/repliquer-pugin.log`, `replication.pugin` = `ok`.
- [x] **Étape 6 :** retirer `/usr/local/sbin/backup-rootfs.sh` d'origine s'il porte un autre nom ou chemin que la table ; ajouter à `test/run_tests.sh` un contrôle « `state.json` existe et a moins de 15 min ». **Commit** `test(nas): recette — état du collecteur frais`.
  > **Fait le 2026-11-29** : étape 5 — `2026-11-29 05:34:45 depot restic de pugin.ovh replique : 39 instantanes, 32G`, `replication.pugin` = `ok`. Étape 6 — ancien `/usr/local/bin/backup-rootfs.sh` (mars 2026, aucun cron, montait `/dev/sdd1` devenu disque RAID puis `rsync --delete`) copié dans `/root/backup-deploy/backup-rootfs.sh.usr-local-bin.20261129-103131` puis supprimé, avec l'accord de Mae ; section 11 de `test/run_tests.sh` ajoutée (commit `f69d5b2`), recette sur le NAS : 14 PASS, 0 FAIL, 1 WARN.

> **Reports de la mise en service (2026-11-29)** :
> - **Bug** (session `/flow bug` dédiée, choix de Mae) : `rootfs_backup` repasse à `warn` après chaque rotation de `/var/log/backup-rootfs.log` (logrotate du 2026-11-29 06:42 : la ligne `OK` est dans `.1.gz`, le courant est vide). `Sources.rootfs_log()` lit `_read_file(ROOTFS_LOG)` seul, alors que `replication_log()` passe par `read_rotated_logs()`. Sauvegarde hebdomadaire + rotation mensuelle `rotate 2` : même `.1.gz` ne couvre pas tous les cas, à étudier dans la session.
>   **Corrigé le 2026-11-29** (`02445ca`) : `rootfs_log()` passe par `read_rotated_logs(…, generations=2)` ; `.2.gz` couvre la rotation hors calendrier par `maxsize 1M` après une sauvegarde en échec bavarde. Déployé (sauvegarde `/root/backup-deploy/20261129-104833/`), `rootfs_backup` = `ok`, « dernière sauvegarde il y a 0 j ».
> - `freshness.*` = `unknown` (« aucun fichier lisible ») : `divers`, `documents`, `musique`, `photos` sont vides ; le contenu est dans `films`, `series`, `animes`. Quels partages surveiller : à trancher par Mae.
> - `test/run_tests.sh` section 6 (`systemctl`) ne teste rien sous sysvinit et ne signale rien : rappel du report du Lot 5.
>   **Corrigé le 2026-11-29** : `check_service` interroge `service NAME status` (codes LSB), tout code non nul donne un FAIL ; la boucle vérifie `ssh` (nom du script d'init Debian, pas `sshd`) et `smbd`. Test `test/unit_recette.sh` (porte 6, `RUN_TESTS_LIB=1`), qui mord sur 3 mutations. Recette sur le NAS : `ssh`/`smbd` PASS, 16 PASS, 0 FAIL, 1 WARN ; service inexistant → FAIL rc=1.
