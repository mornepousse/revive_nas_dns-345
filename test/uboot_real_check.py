"""Test de niveau 2 de scripts/patch_uboot.py, sur l'image U-Boot réelle.

Lit uboot/uboot_recovery.bin (ou $UBOOT_RECOVERY) en 'rb', applique
patch(data, DEFAULT_BOOTCMD) EN MÉMOIRE seulement, et compare le sha256 du
résultat à celui de l'image flashée connue. Rien n'est jamais écrit.

Fichier par défaut absent (clone propre, uboot/*.bin est gitignoré) : SKIP
explicite, code 0. UBOOT_RECOVERY défini mais introuvable : FAIL, code 1.
"""

import hashlib
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
DEFAULT_PATH = os.path.join(ROOT, "uboot", "uboot_recovery.bin")

from patch_uboot import DEFAULT_BOOTCMD, patch  # noqa: E402

EXPECTED_SHA256 = "dd4b650c5fcebbde203a2b34f24f6fe5719140b324f28d8f74b5ece8cb21f855"


def main() -> int:
    path = os.environ.get("UBOOT_RECOVERY")
    if path is not None:
        # Chemin demandé explicitement : son absence est une erreur, pas un skip.
        if not os.path.isfile(path):
            print(f"FAIL: UBOOT_RECOVERY={path} introuvable")
            return 1
    else:
        path = DEFAULT_PATH
        if not os.path.isfile(path):
            print("SKIP: uboot/uboot_recovery.bin absent (clone propre) — niveau 2 non vérifié")
            return 0
    with open(path, "rb") as f:
        data = bytearray(f.read())
    patch(data, DEFAULT_BOOTCMD)
    got = hashlib.sha256(data).hexdigest()
    if got != EXPECTED_SHA256:
        print(f"FAIL: sha256 {got} != attendu {EXPECTED_SHA256}")
        return 1
    print(f"OK: {path} patché en mémoire, sha256 {got}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
