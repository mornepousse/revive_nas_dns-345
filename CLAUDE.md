# nas_dns-345 — Claude Code instructions

## Les deux suites de test ne sont pas interchangeables

- `test/run_tests.sh` — recette d'acceptation **matérielle**, à lancer sur le NAS
  lui-même. Elle lit `/proc/mdstat`, ping la passerelle, interroge `smartctl` et
  `systemctl`. Sur une machine de dev ou un runner CI elle est **garantie rouge**.
  Elle ne se lance jamais hors du NAS.
- `test/host_checks.sh` — les portes exécutables hors cible.

## Tests

- Rapide : `bash test/host_checks.sh` (syntaxe shell + Python, compilation du DTS, cohérence des chemins du README)
- Complet : `bash test/host_checks.sh && bash test/host_checks.sh --strict` (`--strict` ne lance que la porte 7, shellcheck niveau warning)


Les portes de `test/host_checks.sh` :

| # | Porte | Mode |
|---|---|---|
| 1 | `bash -n` sur les scripts shell suivis par git | fast |
| 2 | `shellcheck -S error` | fast |
| 3 | syntaxe Python (`ast.parse`, pas `py_compile` — pas de `__pycache__`) | fast |
| 4 | `dtc` sur `boot/kirkwood-dns345.dts`, code retour seul (avertissements préexistants) | fast |
| 5 | tout chemin `scripts/…`, `tftp/…`, `boot/…`, `test/…`, `images/…` cité par le README existe | fast |
| 6 | tests unitaires `test/unit_*.sh` (logique pure, sans matériel) | fast |
| 7 | `shellcheck -S warning` | full |
| 8 | aucun secret suivi : webhook, clé privée, mot de passe/jeton, IPv4 publique | fast |

`shellcheck` et `dtc` (`device-tree-compiler`) sont **requis** : leur absence est
un échec, pas un skip.

### Norme TDD — nouvelle logique pure
Toute nouvelle fonction de logique pure (parsing /proc et /sys, checksum U-Boot,
hystérésis du ventilateur) : test écrit **d'abord**, ajouté à la suite de tests
de la phase rapide. Le test doit être rouge avant l'implémentation, vert après,
et parallel-safe (pas d'état global muté).

Le code le plus exposé du repo est `scripts/patch_uboot.py` : il réécrit le
bootcmd à l'offset `0x4FAAD` et recalcule le checksum kwbimage. Une erreur y
brique le NAS, et rien ne la rattrape aujourd'hui — toute modification de ce
fichier mérite un test avant le code.
