"""Tests fraîcheur des données, sauvegarde du rootfs et dérive du déploiement
de scripts/nas_health.py.

Arborescences dans tempfile, aucun état global modifié.
"""

import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from nas_health import (  # noqa: E402
    eval_drift,
    eval_freshness,
    eval_rootfs_backup,
    newest_mtime,
    parse_manifest,
    parse_rootfs_log,
)

NOW = 1_795_000_000
DAY = 86400
SHA_A = "a" * 64
SHA_B = "b" * 64
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def touch(path, mtime):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8"):
        pass
    os.utime(path, (mtime, mtime), follow_symlinks=False)


def local_epoch(s):
    return int(time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S")))


def manifest_text(dirty=1):
    return (f"commit {COMMIT}\n"
            f"dirty {dirty}\n"
            f"{SHA_A}  /usr/local/sbin/nas-health\n"
            f"{SHA_B}  /etc/cron.d/nas-health\n")


class TestNewestMtime(unittest.TestCase):
    def test_newest_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            touch(os.path.join(d, "a", "b", "f"), 100)
            touch(os.path.join(d, "g"), 300)
            self.assertEqual(newest_mtime(d), 300)

    def test_newest_mtime_deep(self):
        with tempfile.TemporaryDirectory() as d:
            touch(os.path.join(d, "a", "b", "f"), 500)
            touch(os.path.join(d, "g"), 300)
            self.assertEqual(newest_mtime(d), 500)

    def test_newest_mtime_empty_dir(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "vide", "aussi"))
            self.assertIsNone(newest_mtime(d))

    def test_newest_mtime_no_symlink_follow(self):
        with tempfile.TemporaryDirectory() as outside, tempfile.TemporaryDirectory() as d:
            target = os.path.join(outside, "recent")
            touch(target, NOW)
            touch(os.path.join(d, "vieux"), 100)
            os.symlink(target, os.path.join(d, "lien"))
            os.symlink(outside, os.path.join(d, "lien_dossier"))
            self.assertEqual(newest_mtime(d), 100)

    def test_newest_mtime_missing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(newest_mtime(os.path.join(d, "absent")))


class TestFreshness(unittest.TestCase):
    def test_freshness(self):
        self.assertEqual(eval_freshness(NOW - 5 * DAY, NOW, None)["status"], "ok")
        self.assertEqual(eval_freshness(NOW - 40 * DAY, NOW, None)["status"], "ok")
        self.assertEqual(eval_freshness(NOW - 40 * DAY, NOW, 30)["status"], "warn")
        self.assertEqual(eval_freshness(NOW - 5 * DAY, NOW, 30)["status"], "ok")
        self.assertEqual(eval_freshness(None, NOW, 30)["status"], "unknown")
        self.assertEqual(eval_freshness(None, NOW, None)["status"], "unknown")

    def test_freshness_value_is_int_epoch(self):
        c = eval_freshness(NOW - 5.5 * DAY, NOW, None)
        self.assertEqual(c["value"], int(NOW - 5.5 * DAY))


class TestRootfsBackup(unittest.TestCase):
    def test_rootfs_log(self):
        text = ("2026-11-14 03:10:00 OK /srv/data/.nas-rootfs/rootfs-20261114.tar.gz 812M\n"
                "2026-11-21 03:10:00 OK /srv/data/.nas-rootfs/rootfs-20261121.tar.gz 815M\n"
                "2026-11-28 03:10:00 ECHEC: gzip -t a echoue\n")
        self.assertEqual(parse_rootfs_log(text), local_epoch("2026-11-21 03:10:00"))

    def test_rootfs_log_none(self):
        self.assertIsNone(parse_rootfs_log(None))
        self.assertIsNone(parse_rootfs_log(""))
        self.assertIsNone(parse_rootfs_log("2026-11-28 03:10:00 ECHEC: destination absente\n"))

    def test_rootfs_eval(self):
        self.assertEqual(eval_rootfs_backup(NOW - 3 * DAY, NOW, 8)["status"], "ok")
        self.assertEqual(eval_rootfs_backup(NOW - 9 * DAY, NOW, 8)["status"], "warn")
        c = eval_rootfs_backup(None, NOW, 8)
        self.assertEqual(c["status"], "warn")
        self.assertIn("aucune sauvegarde", c["detail"])

    def test_rootfs_future_unknown(self):
        self.assertEqual(eval_rootfs_backup(NOW + 3 * DAY, NOW, 8)["status"], "unknown")


class TestDrift(unittest.TestCase):
    def test_manifest_parse(self):
        m = parse_manifest(manifest_text())
        self.assertEqual(m["commit"], COMMIT)
        self.assertIs(m["dirty"], True)
        self.assertEqual(m["files"], {"/usr/local/sbin/nas-health": SHA_A,
                                      "/etc/cron.d/nas-health": SHA_B})
        self.assertIs(parse_manifest(manifest_text(dirty=0))["dirty"], False)

    def test_manifest_garbage_none(self):
        for bad in (None, "", "n'importe quoi\n", '{"vers',
                    manifest_text().replace("dirty 1", "dirty oui"),
                    manifest_text().replace(f"commit {COMMIT}", "commit abc"),
                    manifest_text() + "zzz  /etc/passwd\n",
                    manifest_text() + f"{SHA_A}  chemin/relatif\n"):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_manifest(bad))

    def actual_ok(self):
        return {"/usr/local/sbin/nas-health": SHA_A, "/etc/cron.d/nas-health": SHA_B}

    def test_drift_ok(self):
        c = eval_drift(parse_manifest(manifest_text(dirty=0)), self.actual_ok(), NOW)
        self.assertEqual(c["status"], "ok")
        self.assertNotIn("sale", c["detail"])

    def test_drift_changed_warn(self):
        actual = self.actual_ok()
        actual["/etc/cron.d/nas-health"] = "c" * 64
        c = eval_drift(parse_manifest(manifest_text(dirty=0)), actual, NOW)
        self.assertEqual(c["status"], "warn")
        self.assertIn("/etc/cron.d/nas-health", c["detail"])
        self.assertNotIn("/usr/local/sbin/nas-health", c["detail"])

    def test_drift_missing_file_warn(self):
        actual = self.actual_ok()
        actual["/usr/local/sbin/nas-health"] = None
        c = eval_drift(parse_manifest(manifest_text(dirty=0)), actual, NOW)
        self.assertEqual(c["status"], "warn")
        self.assertIn("/usr/local/sbin/nas-health", c["detail"])

    def test_drift_absent_key_warn(self):
        actual = self.actual_ok()
        del actual["/usr/local/sbin/nas-health"]
        c = eval_drift(parse_manifest(manifest_text(dirty=0)), actual, NOW)
        self.assertEqual(c["status"], "warn")

    def test_drift_no_manifest_unknown(self):
        self.assertEqual(eval_drift(None, {}, NOW)["status"], "unknown")

    def test_drift_dirty_tree_detail(self):
        c = eval_drift(parse_manifest(manifest_text(dirty=1)), self.actual_ok(), NOW)
        self.assertEqual(c["status"], "ok")
        self.assertIn("arbre sale au déploiement", c["detail"])


if __name__ == "__main__":
    unittest.main()
