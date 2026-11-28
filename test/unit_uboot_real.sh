#!/bin/sh
# Niveau 2 de patch_uboot.py : image réelle patchée en mémoire, sha256 comparé.
# SKIP explicite (code 0) si uboot/uboot_recovery.bin est absent.
cd "$(dirname "$0")/.." || exit 1
exec python3 -B test/uboot_real_check.py
