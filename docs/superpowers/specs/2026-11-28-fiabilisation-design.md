# Fiabilisation du DNS-345 — design

Date : 2026-11-28. Spec 1 sur 2 de la reprise du projet ; la spec 2 (intégration
Home Assistant et alertes) part de l'API que celle-ci produit.

## Intention

Le NAS est **la** sauvegarde : il réplique chaque nuit le dépôt restic de
pugin.ovh et stocke les médias. Il n'existe pas d'autre copie de ce qu'il
détient. Mae veut **anticiper ce qu'elle ne voit pas** : qu'une dégradation
(disque, RAID, espace, sauvegarde qui n'arrive plus, système qui ne redémarrerait
pas) soit détectée et exposée avant de devenir une perte.

Trois blocs :

- **A. Voir** — le NAS mesure sa propre santé et l'expose dans `/api/status`.
- **B. Pouvoir reconstruire** — tout ce qui tourne sur le NAS est dans le dépôt,
  et le système (rootfs) est sauvegardé.
- **C. Ne pas se briquer soi-même** — `scripts/patch_uboot.py` est couvert par
  des tests.

## État constaté (2026-11-28, lecture seule sur le NAS)

- Debian Bookworm, sysvinit (pas de systemd), Python 3, 486 Mo de RAM.
- Disques : `sda1` (4 Go, ext3) = rootfs, **hors RAID**, 79 % plein.
  `md0` = RAID 5 sur `sda2 sdb1 sdc1 sdd1`, ext4, monté sur `/srv/data`
  (2,7 To, 22 %). Les 4 disques ont ~32 000-33 000 h, même âge.
- `/srv/data` est exporté **en entier** : Samba `[data]` et NFS
  `192.168.1.0/24(rw,all_squash,anonuid=999,anongid=998)`.
- Correctifs de l'audit d'août appliqués : fake-hwclock, swap, `Errors behavior:
  Remount read-only`, smartd (service `smartmontools`). Les scripts déployés
  `nas-dashboard.py` et `fan-control.sh` sont identiques au dépôt (sha256).
- Scrub : `/etc/cron.d/mdadm` lance `checkarray` le premier dimanche du mois.
  `mismatch_cnt` = 0.
- Réplication : `/etc/cron.d/repliquer-pugin`, 5 h 30, script
  `/usr/local/sbin/repliquer-pugin` (rsync miroir vers
  `/srv/data/pugin/restic-depot`), journal `/var/log/repliquer-pugin.log`, une
  ligne par succès, de la forme exacte :
  `2026-11-28 05:34:17 depot restic de pugin.ovh replique : 38 instantanes, 30G`.
  Les échecs passent par `notify.sh` et ne produisent pas cette ligne.
  38 instantanés, 23 → 30 Go entre le 24 et le 28/11.
- U-Boot en NAND (`/dev/mtd0`, lu le 2026-11-28) = **exactement**
  `patch(uboot/uboot_recovery.bin, DEFAULT_BOOTCMD)` (sha256 vérifié). Donc
  `uboot_recovery.bin` est l'image d'origine (bootcmd stock, checksum valide) et
  aucun des autres `.bin` n'est l'image flashée (`uboot_patched.bin` et
  `uboot_modified.bin` ont un checksum faux ; `uboot_debian.bin` porte un ancien
  bootcmd). sha256 de l'image flashée :
  `dd4b650c5fcebbde203a2b34f24f6fe5719140b324f28d8f74b5ece8cb21f855`.
- Zone bootcmd de recovery : **102 octets** à `0x4FAAD` (bootcmd stock de 101
  caractères + NUL), suivie immédiatement de la chaîne `root=…` à `0x4FB13`.
  Le commentaire du script (« 101 bytes with null ») est faux d'un octet ;
  `RECOVERY_BOOTCMD_MAXLEN = 100` reste du côté sûr (`patch()` écrit 101 octets,
  n'atteint jamais `0x4FB13`).
- `uboot/*.bin` est dans `.gitignore` (données propres à l'appareil) : absent
  d'un clone propre.
- IP privées déjà présentes dans le dépôt : `192.168.1.0/24` (README,
  `harden.sh`), `192.168.1.27` (`apply-audit-fixes.sh`).
- Notification : `/usr/local/bin/notify.sh` (Discord, conf
  `/etc/restic/notify.conf`). **Sort en 0 si le webhook est vide.**
- **Hors dépôt**, présents seulement sur le NAS : `notify.sh`,
  `repliquer-pugin`, `sauvegarde-pugin.sh` (retiré le 2026-08-15, cron renommé
  `.retire`), `backup-rootfs.sh`, `/root/transfert.sh`.
  Les secrets sont déjà hors des scripts (`/etc/restic-replication/`,
  `/etc/restic/*.passe`, `notify.conf`).
- `backup-rootfs.sh` n'a **jamais tourné** (aucun cron, aucun journal) et est
  **dangereux** : il prend `/dev/sdd1` pour une clé USB, or c'est un membre du
  RAID. Le `mount` échouerait (`|| true`) et `rsync` copierait le rootfs dans
  `/mnt/usb` sur le rootfs lui-même (825 Mo libres) : rootfs plein.
- Dossiers `documents`, `photos`, `musique`, `divers` vides : aucun PC ne
  sauvegarde sur le NAS aujourd'hui.

### Angles morts de l'API actuelle (`scripts/webui.py`)

- `get_raid_status()` part de `"OK"` et ne bascule que sur un `_` : si `md0`
  n'est pas assemblé, l'API dit `OK`.
- `get_smart()` ne lit que le verdict global, la température, les heures et
  l'attribut 5. Ni 197 (pending), ni 198 (offline uncorrectable), ni 199 (CRC).
- L'espace disque et la dernière sauvegarde sont calculés pour la page HTML mais
  absents de `/api/status`.
- Rien sur l'heure système, les erreurs FS, un remontage en lecture seule, les
  erreurs ATA, la fraîcheur de la réplication.

## Objectifs

1. Chaque risque listé au bloc A est mesuré et a un statut `ok | warn | crit |
   unknown`, exposé dans `/api/status`.
2. **Un contrôle qui n'a pas pu s'exécuter rend `unknown`, jamais `ok`.**
3. Toute la logique de parsing est en fonctions pures testées hors cible, écrites
   test d'abord (norme TDD du `CLAUDE.md`).
4. Tout script qui tourne sur le NAS a sa source dans le dépôt, sans secret, et
   se déploie par un script idempotent.
5. Le rootfs est sauvegardé chaque semaine sur le RAID, hors de portée des
   partages, avec une procédure de restauration écrite.
6. `patch_uboot.py` a des tests qui échoueraient sur un mauvais offset, un
   mauvais checksum ou une écriture hors zone.

## Non-objectifs

- Alertes, notifications, Home Assistant, `ha-monitoring.yaml` : spec 2.
  Cette spec livre la donnée, pas l'alerte.
- Sauvegarde des PC vers le NAS, copie hors site du NAS.
- La rétention du dépôt restic (elle se règle sur pugin.ovh ; ici on la mesure).
- Le thermique (réglé en août).
- Migrer le rootfs en RAID 1.

## Anti-objectifs (échec même si « ça marche »)

- Un statut `ok` affiché alors que la mesure a échoué ou n'a pas eu lieu.
- Un collecteur qui ralentit le NAS ou le partage (CPU ARMv5, 486 Mo).
- Un secret, une clé ou une IP du réseau privé dans le dépôt public.
- Une sauvegarde rootfs lisible via Samba ou NFS (elle contient `/etc/shadow`
  et les secrets).
- Un test de `patch_uboot.py` qui modifie un fichier de `uboot/`.

## Contraintes

- Dépôt **public**.
- sysvinit : cron et scripts init, pas de timer ni d'unité systemd.
- Python 3 de Bookworm, **bibliothèque standard seule**, rien via pip.
- Tests hors cible lancés par `test/host_checks.sh` (porte 6 : `test/unit_*.sh`),
  parallel-safe, sans matériel. `test/run_tests.sh` ne tourne que sur le NAS.
- `shellcheck -S warning` propre, Python valide pour `ast.parse`.

## Approches considérées (bloc A)

1. **Enrichir `webui.py`**, contrôles faits à chaque requête. Simple, mais
   `smartctl` × 4 et un parcours de 552 Go ralentissent l'API, et rien n'est
   partagé entre page, HA et alertes.
2. **Collecteur lancé par cron qui écrit un fichier d'état ; `webui.py` le
   sert.** — **Retenu par Mae.** Parsing en fonctions pures testables, API
   instantanée, une seule source pour la spec 2. Coût : un composant de plus,
   qui doit lui-même signaler qu'il ne tourne plus (âge de l'état).

Blocs B et C : une seule voie raisonnable chacun (ci-dessous). Un dépôt privé
séparé pour les scripts du NAS a été écarté : il coupe le projet en deux pour
peu de gain, les secrets étant déjà externalisés.

## Design

### A. Collecteur de santé

- `scripts/nas_health.py` : module importable (fonctions pures) + `main()`.
  Lancé par `/etc/cron.d/nas-health` toutes les 5 min, en root, sous `nice` /
  `ionice -c3`.
- Écrit `/var/lib/nas-health/state.json` de façon atomique (fichier temporaire +
  `rename`). Persistant pour garder l'historique court nécessaire aux tendances.
- Les contrôles coûteux (SMART, parcours de `/srv/data`) ont leur propre période
  (1 h) ; le collecteur réutilise le résultat précédent entre deux, avec son
  horodatage.
- Chaque contrôle produit :
  `{"status": "ok|warn|crit|unknown", "value": …, "detail": "…", "checked_at": <epoch>}`.
  Statut global = le pire ; `unknown` compte comme pire que `ok`.

Contrôles :

| Contrôle | Mesure | Statut |
|---|---|---|
| `raid` | `md0` présent et `active` dans `/proc/mdstat`, `[n/n]`, `[U…U]`, action en cours, `mismatch_cnt` | absent ou dégradé → crit ; resync/recovery → warn ; `mismatch_cnt` > 0 → warn |
| `scrub` | date du dernier `check` terminé | aucun depuis 40 j → warn |
| `smart.<dev>` | verdict, attributs 5, 197, 198, 199, température, heures | FAILED → crit ; 197 ou 198 > 0 → warn ; 5 ou 199 en hausse par rapport à l'état précédent → warn |
| `smartd` | processus présent | absent → warn |
| `space./`, `space./srv/data` | % utilisé | ≥ 85 % warn, ≥ 95 % crit |
| `replication.pugin` | dernière ligne de succès du journal, taille du dépôt, historique des tailles | succès > 36 h → crit ; projection de remplissage de `/srv/data` < 60 j → warn |
| `freshness.<dossier>` | mtime du fichier le plus récent par dossier de 1er niveau de `/srv/data` | exposé seulement ; seuil par dossier optionnel dans `/etc/default/nas-health` |
| `rootfs_backup` | âge de la dernière archive réussie | > 8 j → warn ; aucune → warn |
| `filesystems` | `/` ou `/srv/data` monté `ro` ; compteur d'erreurs `tune2fs -l` | `ro` → crit ; erreurs > 0 → warn |
| `ata_errors` | erreurs ATA/I/O du noyau depuis le boot | > 0 → warn |
| `clock` | année plausible, NTP actif | année < 2026 → crit ; NTP arrêté → warn |
| `notify_config` | webhook présent dans `notify.conf` | absent → warn |
| `drift` | sha256 des fichiers déployés vs manifeste du déploiement | écart → warn |

Seuils réglables dans `/etc/default/nas-health` ; valeurs ci-dessus = défauts.

### A'. API et page

- `webui.py` lit l'état et l'ajoute à `/api/status` sous une clé `health`
  (statut global, `age` de l'état, contrôles). Si l'état manque ou a plus de
  15 min, `health.status = "unknown"`.
- **Compatibilité** : les clés existantes restent (`ha-monitoring.yaml` en
  dépend : `uptime`, `temps`, `fan`, `load`, `memory`, `raid`, `smart[].dev/
  health/temp`, `services`). `raid` dérive désormais du collecteur et peut
  valoir en plus `MISSING` ou `UNKNOWN`. `smart[]` gagne les attributs
  197/198/199. Ajout de `disks` (espace) et `last_backup`.
- La page HTML affiche un bandeau de synthèse et la liste des contrôles non
  `ok`.

### B. Pouvoir reconstruire

- Importer dans `scripts/nas/` (nom indicatif) : `notify.sh`,
  `repliquer-pugin`, le fichier cron associé. Nom d'hôte, compte et chemins
  distants lus depuis la config non suivie (`/etc/restic-replication/`), pas en
  dur. `sauvegarde-pugin.sh` (retiré) n'est pas importé.
- `backup-rootfs.sh` est **réécrit** : archive hebdomadaire datée du rootfs
  (exclusions : `/proc /sys /dev /run /tmp /mnt /srv/data`, swap, caches) dans
  `/srv/data/.nas-rootfs/`, répertoire `root:root 0700` (inaccessible à
  l'utilisateur anonyme 999 de NFS et aux comptes Samba), 4 archives conservées,
  journal daté que lit le contrôle `rootfs_backup`. Échec si la destination
  n'est pas sur `md0` monté.
- `scripts/deploy.sh [user@host]` (remplace à terme `apply-audit-fixes.sh`) :
  **lancé depuis la machine de dev, pousse par SSH**, comme
  `apply-audit-fixes.sh`. Idempotent, mode `--dry-run` qui montre le diff avec
  ce qui est installé sur le NAS, sauvegarde ce qu'il remplace, installe scripts
  et fichiers cron, écrit `/var/lib/nas-health/manifest` (commit `git rev-parse
  HEAD` du dépôt local, drapeau « arbre sale », sha256 de chaque fichier
  installé). L'import initial des scripts présents seulement sur le NAS se fait
  une fois, à la main par `scp`, avant nettoyage et commit.
- Nouvelle porte dans `host_checks.sh` : aucun secret dans les fichiers suivis —
  URL de webhook, clé privée (`BEGIN … PRIVATE KEY`), affectation de mot de passe
  ou de jeton, **IPv4 publique**. Les IPv4 privées (RFC 1918) sont tolérées :
  elles ne révèlent rien hors du réseau local et le dépôt en contient déjà. Pas
  de réécriture de l'historique git.
- README : section « Restaurer le rootfs depuis une archive » et section
  « Santé du NAS » (contrôles, seuils, fichier d'état).

### C. `patch_uboot.py`

Tests écrits **avant** toute modification. Deux niveaux :

**Niveau 1 — image synthétique, toujours exécuté (porte 6).** Le test fabrique
en mémoire une image de 1 Mio : octets pseudo-aléatoires à graine fixe, un
bootcmd de 101 caractères + NUL à `0x4FAAD`, une chaîne sentinelle à `0x4FB13`,
le checksum de données correct à `0x73E5C`. Rien de propre à l'appareil n'est
commité. Assertions :

- `calculate_data_checksum()` = checksum stocké.
- `patch()` ne modifie que `[0x4FAAD, 0x4FAAD + 101)` et `[0x73E5C, 0x73E60)` ;
  tout le reste, **dont la sentinelle à `0x4FB13`**, est identique octet pour
  octet.
- Après `patch()`, le checksum recalculé = checksum stocké.
- `patch(A)` puis `patch(B)` = `patch(B)` seul (l'ancien bootcmd ne laisse aucun
  résidu).
- Un bootcmd de plus de `RECOVERY_BOOTCMD_MAXLEN` caractères est refusé (sortie
  non nulle, image intacte), pas tronqué.

Le test « re-patcher avec le bootcmd d'origine redonne l'original » est
**abandonné** : le bootcmd stock (101 caractères) dépasse la limite volontaire
de 100. On ne relève pas cette limite dans cette spec.

**Niveau 2 — images réelles, si `uboot/uboot_recovery.bin` est présent.**
`patch(uboot_recovery.bin, DEFAULT_BOOTCMD)` doit avoir le sha256 de l'image
flashée (ci-dessus). Sur un clone propre, ce test s'annonce **SKIP explicitement**
dans la sortie, il ne passe pas en silence. Le sha256 attendu est commité (il ne
révèle rien) ; les images, non.

Si un test révèle un défaut de `patch_uboot.py`, on s'arrête et on en parle
avant de corriger. La correction du commentaire « 101 bytes with null » →
« 102 » est permise (commentaire seul).

## Laissé au builder

- Source de la date du dernier scrub (journal noyau via busybox-syslogd,
  observation de `sync_action` par le collecteur, ou autre).
- Format d'archive du rootfs (gzip ou autre, au regard du CPU ARMv5).
- Comment interroger SMART sans réveiller un disque en veille.
- Forme exacte des fixtures (sorties réelles capturées + cas de panne
  synthétiques).
- Ce que fait `/root/transfert.sh` et s'il doit entrer dans le dépôt.
