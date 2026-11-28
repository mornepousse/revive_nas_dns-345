"""Tests espace, systèmes de fichiers, erreurs ATA, horloge et notify de
scripts/nas_health.py.

Cas fabriqués à partir des fixtures réelles mounts.txt, tune2fs_md0.txt et
dmesg_boot.txt. Logique pure, aucun état global modifié.
"""

import calendar
import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
FIX = os.path.join(ROOT, "test", "fixtures", "nas_health")

from nas_health import (  # noqa: E402
    count_ata_errors,
    eval_ata,
    eval_clock,
    eval_filesystems,
    eval_notify,
    eval_space,
    parse_mounts,
    parse_notify_conf,
    parse_tune2fs_errors,
)

NOW = calendar.timegm((2026, 11, 28, 12, 0, 0))
REQUIRED = ["/", "/srv/data"]


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


MOUNTS_TXT = fixture("mounts.txt")
TUNE2FS = fixture("tune2fs_md0.txt")
DMESG = fixture("dmesg_boot.txt")


def statvfs(blocks, bfree, bavail, frsize=4096):
    return SimpleNamespace(f_frsize=frsize, f_blocks=blocks, f_bfree=bfree, f_bavail=bavail)


class TestMounts(unittest.TestCase):
    def test_mounts_fixture(self):
        m = parse_mounts(MOUNTS_TXT)
        self.assertEqual(m["/"]["device"], "/dev/sda1")
        self.assertEqual(m["/"]["fstype"], "ext3")
        self.assertIn("rw", m["/"]["options"])
        self.assertEqual(m["/srv/data"]["device"], "/dev/md0")
        self.assertEqual(m["/srv/data"]["options"], ["rw", "noatime", "stripe=384"])

    def test_mounts_octal_escape(self):
        m = parse_mounts("/dev/sdx1 /mnt/a\\040b ext4 rw 0 0\n")
        self.assertIn("/mnt/a b", m)

    def test_mounts_last_wins(self):
        m = parse_mounts("/dev/a /x ext4 rw 0 0\n/dev/b /x ext4 ro 0 0\n")
        self.assertEqual(m["/x"]["device"], "/dev/b")


class TestSpace(unittest.TestCase):
    def setUp(self):
        self.mounts = parse_mounts(MOUNTS_TXT)

    def space(self, st, mount="/srv/data", mounts="default"):
        mounts = self.mounts if mounts == "default" else mounts
        return eval_space(mount, mounts, st, 85, 95, NOW)

    def test_space_levels(self):
        self.assertEqual(self.space(statvfs(100, 78, 78))["status"], "ok")
        self.assertEqual(self.space(statvfs(100, 15, 15))["status"], "warn")
        self.assertEqual(self.space(statvfs(100, 5, 5))["status"], "crit")

    def test_space_value(self):
        chk = self.space(statvfs(100, 78, 78))
        self.assertEqual(chk["value"], {"pct": 22, "total": 409600, "avail": 319488})
        self.assertEqual(chk["checked_at"], NOW)

    def test_space_pct_like_df(self):
        # Blocs réservés : used = 80, avail = 15 -> ceil(8000 / 95) = 85
        self.assertEqual(self.space(statvfs(100, 20, 15))["value"]["pct"], 85)

    def test_space_unmounted_is_unknown(self):
        mounts = {k: v for k, v in self.mounts.items() if k != "/srv/data"}
        chk = self.space(statvfs(100, 78, 78), mounts=mounts)
        self.assertEqual(chk["status"], "unknown")
        self.assertEqual(chk["detail"], "non monté")

    def test_space_mounts_unreadable_unknown(self):
        self.assertEqual(self.space(statvfs(100, 78, 78), mounts=None)["status"], "unknown")

    def test_space_statvfs_none_unknown(self):
        self.assertEqual(self.space(None)["status"], "unknown")


class TestFilesystems(unittest.TestCase):
    def setUp(self):
        self.mounts = parse_mounts(MOUNTS_TXT)

    def test_filesystems_ok(self):
        chk = eval_filesystems(self.mounts, {"/": 0, "/srv/data": 0}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "ok")
        self.assertEqual(chk["checked_at"], NOW)

    def test_filesystems_ro_crit(self):
        mounts = parse_mounts(MOUNTS_TXT.replace("/dev/sda1 / ext3 rw,noatime",
                                                 "/dev/sda1 / ext3 ro,noatime"))
        chk = eval_filesystems(mounts, {"/": 0, "/srv/data": 0}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "crit")

    def test_filesystems_missing_mount_is_crit(self):
        mounts = {k: v for k, v in self.mounts.items() if k != "/srv/data"}
        chk = eval_filesystems(mounts, {"/": 0, "/srv/data": None}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "crit")

    def test_filesystems_errors_warn(self):
        chk = eval_filesystems(self.mounts, {"/": 0, "/srv/data": 3}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "warn")

    def test_filesystems_errors_unreadable_unknown(self):
        chk = eval_filesystems(self.mounts, {"/": None, "/srv/data": 0}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "unknown")

    def test_filesystems_mounts_unreadable_unknown(self):
        chk = eval_filesystems(None, {"/": 0, "/srv/data": 0}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "unknown")

    def test_tune2fs_no_error_line_is_zero(self):
        self.assertNotIn("FS Error count", TUNE2FS)
        self.assertEqual(parse_tune2fs_errors(TUNE2FS), 0)

    def test_tune2fs_error_count(self):
        text = TUNE2FS.replace("Checksum type:", "FS Error count:           3\nChecksum type:")
        self.assertEqual(parse_tune2fs_errors(text), 3)

    def test_tune2fs_garbage_none(self):
        self.assertIsNone(parse_tune2fs_errors("tune2fs: Bad magic number in super-block"))
        self.assertIsNone(parse_tune2fs_errors(""))
        self.assertIsNone(parse_tune2fs_errors(None))


class TestAta(unittest.TestCase):
    def test_ata_count(self):
        self.assertEqual(count_ata_errors(DMESG), 0)
        text = (DMESG + "[ 9000.1] ata3.00: exception Emask 0x0 SAct 0x0 SErr 0x0 action 0x0\n"
                "[ 9000.2] blk_update_request: I/O error, dev sdc, sector 123 op 0x0:(READ)\n")
        self.assertEqual(count_ata_errors(text), 2)

    def test_ata_count_none(self):
        self.assertIsNone(count_ata_errors(None))

    def test_ata_eval(self):
        self.assertEqual(eval_ata(0, NOW)["status"], "ok")
        self.assertEqual(eval_ata(2, NOW)["status"], "warn")
        self.assertEqual(eval_ata(None, NOW)["status"], "unknown")


class TestClockNotify(unittest.TestCase):
    def test_clock(self):
        self.assertEqual(eval_clock(NOW, True, 2026)["status"], "ok")
        self.assertEqual(eval_clock(1000, True, 2026)["status"], "crit")
        self.assertEqual(eval_clock(1000, None, 2026)["status"], "crit")
        self.assertEqual(eval_clock(NOW, False, 2026)["status"], "warn")
        self.assertEqual(eval_clock(NOW, None, 2026)["status"], "unknown")

    def test_notify(self):
        conf = 'DISCORD_WEBHOOK="https://x"\n'
        self.assertTrue(parse_notify_conf(conf))
        self.assertFalse(parse_notify_conf('DISCORD_WEBHOOK=""\n'))
        self.assertFalse(parse_notify_conf(None))
        self.assertEqual(eval_notify(conf, NOW)["status"], "ok")
        self.assertEqual(eval_notify('DISCORD_WEBHOOK=""\n', NOW)["status"], "warn")
        self.assertEqual(eval_notify(None, NOW)["status"], "warn")

    def test_notify_value_never_contains_url(self):
        conf = 'DISCORD_WEBHOOK="https://example.invalid/hook"\n'
        chk = eval_notify(conf, NOW)
        self.assertNotIn("example.invalid", repr(chk))


class TestReviewFixes(unittest.TestCase):
    # I6 : dmesg vide
    def test_ata_empty_dmesg_none(self):
        self.assertIsNone(count_ata_errors(""))
        self.assertIsNone(count_ata_errors("  \n\t\n"))

    # M2 : / absent de mounts = lecture illisible
    def test_filesystems_root_absent_unknown(self):
        mounts = {k: v for k, v in parse_mounts(MOUNTS_TXT).items() if k != "/"}
        chk = eval_filesystems(mounts, {"/": 0, "/srv/data": 0}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "unknown")

    def test_filesystems_empty_mounts_unknown(self):
        chk = eval_filesystems({}, {"/": 0, "/srv/data": 0}, REQUIRED, NOW)
        self.assertEqual(chk["status"], "unknown")

    # M4 : rien à contrôler n'est pas « ok »
    def test_filesystems_required_empty_unknown(self):
        chk = eval_filesystems(parse_mounts(MOUNTS_TXT), {}, [], NOW)
        self.assertEqual(chk["status"], "unknown")


class TestFixturesScrubbed(unittest.TestCase):
    def test_no_uuid_left_in_fixtures(self):
        import re
        rx = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        for name in sorted(os.listdir(FIX)):
            for u in rx.findall(fixture(name)):
                self.assertEqual(u, "00000000-0000-0000-0000-000000000000", name)


if __name__ == "__main__":
    unittest.main()
