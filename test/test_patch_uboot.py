"""Tests de niveau 1 de scripts/patch_uboot.py, sur une image synthétique.

Aucun fichier de uboot/ n'est lu ni écrit : l'image est fabriquée en mémoire
(1 Mio pseudo-aléatoire à graine fixe), avec le bootcmd d'origine à 0x4FAAD,
une sentinelle juste après le champ, et un checksum kwbimage valide.
"""

import contextlib
import io
import os
import random
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from patch_uboot import (  # noqa: E402
    DATA_CHECKSUM_OFFSET,
    DEFAULT_BOOTCMD,
    ORIGINAL_BOOTCMD,
    RECOVERY_BOOTCMD_MAXLEN,
    RECOVERY_BOOTCMD_OFFSET,
    calculate_data_checksum,
    patch,
)

# Valeurs attendues écrites en dur : une constante déplacée dans le script
# doit faire rougir les tests, pas les suivre.
BOOT, BOOT_END = 0x4FAAD, 0x4FAAD + 101
CK, CK_END = 0x73E5C, 0x73E60
SENTINEL_AT = 0x4FB13
SENTINEL = b"root=SENTINEL\0"

assert len(ORIGINAL_BOOTCMD) == 101


def oracle_checksum(img) -> int:
    """Checksum kwbimage v0 calculé indépendamment de patch_uboot :
    somme 32 bits LE des mots de 0x200 (srcaddr) à 0x73E5C exclu."""
    return sum(struct.unpack_from("<%dI" % ((0x73E5C - 0x200) // 4), img, 0x200)) & 0xFFFFFFFF


def make_image() -> bytearray:
    img = bytearray(random.Random(345).randbytes(1 << 20))
    cmd = ORIGINAL_BOOTCMD.encode("ascii") + b"\0"
    img[BOOT:BOOT + len(cmd)] = cmd
    img[SENTINEL_AT:SENTINEL_AT + len(SENTINEL)] = SENTINEL
    struct.pack_into("<I", img, CK, oracle_checksum(img))
    return img


def changed(a, b):
    return [i for i in range(len(a)) if a[i] != b[i]]


def stored_checksum(img) -> int:
    return struct.unpack_from("<I", img, CK)[0]


class PatchUbootLevel1(unittest.TestCase):
    def test_constants_match_layout(self):
        self.assertEqual(RECOVERY_BOOTCMD_OFFSET, BOOT)
        self.assertEqual(DATA_CHECKSUM_OFFSET, CK)

    def test_checksum_matches_stored(self):
        img = make_image()
        self.assertEqual(calculate_data_checksum(img), stored_checksum(img))

    def test_patch_touches_only_bootcmd_and_checksum(self):
        img = make_image()
        orig = bytes(img)
        patch(img, DEFAULT_BOOTCMD)
        diff = changed(orig, img)
        self.assertTrue(diff)
        for i in diff:
            self.assertTrue(BOOT <= i < BOOT_END or CK <= i < CK_END, hex(i))
        self.assertEqual(bytes(img[SENTINEL_AT:SENTINEL_AT + len(SENTINEL)]), SENTINEL)

    def test_patch_writes_bootcmd(self):
        img = make_image()
        patch(img, DEFAULT_BOOTCMD)
        cmd = DEFAULT_BOOTCMD.encode("ascii")
        self.assertEqual(bytes(img[BOOT:BOOT + len(cmd) + 1]), cmd + b"\0")

    def test_checksum_valid_after_patch(self):
        img = make_image()
        returned = patch(img, DEFAULT_BOOTCMD)
        self.assertEqual(oracle_checksum(img), stored_checksum(img))
        self.assertEqual(calculate_data_checksum(img), stored_checksum(img))
        self.assertEqual(returned, stored_checksum(img))

    def test_short_command_padded_with_nul(self):
        img = make_image()
        cmd = b"boot"
        patch(img, cmd.decode("ascii"))
        self.assertEqual(bytes(img[BOOT:BOOT + len(cmd) + 1]), cmd + b"\0")
        tail = bytes(img[BOOT + len(cmd) + 1:BOOT_END])
        self.assertEqual(tail, b"\0" * len(tail))
        self.assertEqual(oracle_checksum(img), stored_checksum(img))

    def test_repatch_leaves_no_residue(self):
        a = make_image()
        patch(a, "A" * 100)
        patch(a, DEFAULT_BOOTCMD)
        b = make_image()
        patch(b, DEFAULT_BOOTCMD)
        self.assertEqual(a, b)

    def test_maxlen_accepted(self):
        img = make_image()
        self.assertEqual(RECOVERY_BOOTCMD_MAXLEN, 100)
        patch(img, "x" * 100)
        self.assertEqual(bytes(img[BOOT:BOOT_END]), b"x" * 100 + b"\0")
        self.assertEqual(oracle_checksum(img), stored_checksum(img))

    def test_too_long_rejected_image_intact(self):
        img = make_image()
        orig = bytes(img)
        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(out):
            patch(img, "x" * 101)   # en dur : 101 = MAXLEN + 1, ne suit pas une mutation
        self.assertIn("too long", out.getvalue())
        self.assertNotEqual(cm.exception.code, 0)
        self.assertEqual(bytes(img), orig)


class PatchUbootMain(unittest.TestCase):
    """main() de bout en bout, en sous-processus, dans un répertoire temporaire."""

    def run_main(self, tmp, data):
        src = os.path.join(tmp, "in.bin")
        dst = os.path.join(tmp, "out.bin")
        with open(src, "wb") as f:
            f.write(data)
        proc = subprocess.run(
            [sys.executable, "-B", os.path.join("scripts", "patch_uboot.py"), src, dst],
            cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        return proc, dst

    def test_main_writes_patched_image(self):
        expected = make_image()
        patch(expected, DEFAULT_BOOTCMD)
        with tempfile.TemporaryDirectory() as tmp:
            proc, dst = self.run_main(tmp, bytes(make_image()))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            with open(dst, "rb") as f:
                out = f.read()
        self.assertEqual(len(out), 1 << 20)
        self.assertEqual(out, bytes(expected))

    def test_main_rejects_wrong_size_without_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, dst = self.run_main(tmp, bytes(make_image())[:-1])
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(os.path.exists(dst))


if __name__ == "__main__":
    unittest.main()
