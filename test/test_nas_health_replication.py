"""Tests réplication de scripts/nas_health.py : journal de repliquer-pugin,
rotation (.1, .1.gz), projection de remplissage et évaluation.

Fixture réelle repliquer.log ; les cas de panne sont fabriqués dans les tests.
Fichiers temporaires dans tempfile, aucun état global modifié.
"""

import gzip
import math
import os
import random
import sys
import tempfile
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
FIX = os.path.join(ROOT, "test", "fixtures", "nas_health")

from nas_health import (  # noqa: E402
    eval_replication,
    parse_human_size,
    parse_replication_log,
    project_days_to_full,
    read_rotated_logs,
)

NOW = 1_795_000_000
DAY = 86400
GIB = 2 ** 30


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


LOG = fixture("repliquer.log")


def local_epoch(s):
    """Heure locale du journal -> epoch, comme le module (time.mktime)."""
    return int(time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S")))


def success_line(stamp, n, size):
    return f"{stamp} depot restic de pugin.ovh replique : {n} instantanes, {size}"


def growth_entries(end, days, per_day, start_size=100 * GIB):
    """Une entrée par jour finissant à `end`, taille croissante de per_day."""
    return [(end - (days - 1 - i) * DAY, 38, start_size + i * per_day) for i in range(days)]


class TestHumanSize(unittest.TestCase):
    def test_human_size(self):
        self.assertEqual(parse_human_size("30G"), 30 * GIB)
        self.assertEqual(parse_human_size("1.5T"), int(1.5 * 2 ** 40))
        self.assertEqual(parse_human_size("512M"), 512 * 2 ** 20)
        self.assertEqual(parse_human_size("4.0K"), 4096)
        self.assertEqual(parse_human_size("0"), 0)
        self.assertEqual(parse_human_size("12"), 12)

    def test_human_size_garbage_raises(self):
        for bad in ("", "G", "12X", "-3G", "1.2.3M"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_human_size(bad)


class TestParseLog(unittest.TestCase):
    def test_parse_fixture(self):
        entries = parse_replication_log(LOG)
        self.assertTrue(entries)
        self.assertEqual(entries[-1], (local_epoch("2026-11-28 05:34:17"), 38, 30 * GIB))

    def test_parse_ignores_failures(self):
        text = (success_line("2026-11-27 05:36:10", 38, "29G") + "\n"
                "2026-11-28 05:30:02 ECHEC: le tirage rsync a echoue\n")
        entries = parse_replication_log(text)
        self.assertEqual(entries, [(local_epoch("2026-11-27 05:36:10"), 38, 29 * GIB)])

    def test_parse_ignores_bad_size(self):
        text = success_line("2026-11-27 05:36:10", 38, "beaucoup")
        self.assertEqual(parse_replication_log(text), [])

    def test_parse_none(self):
        self.assertIsNone(parse_replication_log(None))
        self.assertEqual(parse_replication_log(""), [])


class TestRotatedLogs(unittest.TestCase):
    def test_read_rotated_logs_includes_gz(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "repliquer-pugin.log")
            with open(base, "w", encoding="utf-8"):
                pass
            with gzip.open(base + ".1.gz", "wt", encoding="utf-8") as f:
                f.write(success_line("2026-11-20 05:32:06", 36, "13G") + "\n")
            with open(base + ".1", "w", encoding="utf-8") as f:
                f.write(success_line("2026-11-27 05:36:10", 38, "29G"))  # sans \n final
            with open(base, "a", encoding="utf-8") as f:
                f.write(success_line("2026-11-28 05:34:17", 38, "30G") + "\n")
            text = read_rotated_logs(base)
            self.assertIsNotNone(text)
            self.assertIn("13G", text)
            self.assertLess(text.index("13G"), text.index("29G"))
            self.assertLess(text.index("29G"), text.index("30G"))
            self.assertEqual(len(parse_replication_log(text)), 3)

    def test_read_rotated_logs_gz_only(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "repliquer-pugin.log")
            with open(base, "w", encoding="utf-8"):
                pass
            with gzip.open(base + ".1.gz", "wt", encoding="utf-8") as f:
                f.write(success_line("2026-11-20 05:32:06", 36, "13G") + "\n")
            self.assertEqual(len(parse_replication_log(read_rotated_logs(base))), 1)

    def test_read_rotated_logs_corrupt_gz_skipped(self):
        # En-tête gzip valide suivi d'octets aléatoires : zlib.error à la lecture.
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "repliquer-pugin.log")
            with open(base + ".1.gz", "wb") as f:
                f.write(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03" + random.Random(345).randbytes(256))
            with open(base, "w", encoding="utf-8") as f:
                f.write(success_line("2026-11-28 05:34:17", 38, "30G") + "\n")
            text = read_rotated_logs(base)
            self.assertIsNotNone(text)
            self.assertEqual(parse_replication_log(text),
                             [(local_epoch("2026-11-28 05:34:17"), 38, 30 * GIB)])

    def test_read_rotated_logs_generations(self):
        # .2.gz lu seulement si demandé, et toujours avant .1.gz puis le courant.
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "repliquer-pugin.log")
            with gzip.open(base + ".2.gz", "wt", encoding="utf-8") as f:
                f.write(success_line("2026-11-13 05:31:00", 35, "11G") + "\n")
            with gzip.open(base + ".1.gz", "wt", encoding="utf-8") as f:
                f.write(success_line("2026-11-20 05:32:06", 36, "13G") + "\n")
            with open(base, "w", encoding="utf-8") as f:
                f.write(success_line("2026-11-28 05:34:17", 38, "30G") + "\n")
            self.assertNotIn("11G", read_rotated_logs(base))
            text = read_rotated_logs(base, generations=2)
            self.assertLess(text.index("11G"), text.index("13G"))
            self.assertLess(text.index("13G"), text.index("30G"))

    def test_read_rotated_logs_none_when_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(read_rotated_logs(os.path.join(d, "repliquer-pugin.log")))


class TestProjection(unittest.TestCase):
    def test_projection_growth(self):
        pts = [(t, s) for t, _, s in growth_entries(NOW, 10, GIB)]
        self.assertAlmostEqual(project_days_to_full(pts, 10 * GIB, NOW), 10.0, places=1)

    def test_projection_flat_inf(self):
        pts = [(t, s) for t, _, s in growth_entries(NOW, 10, 0)]
        self.assertEqual(project_days_to_full(pts, 10 * GIB, NOW), math.inf)

    def test_projection_shrinking_inf(self):
        pts = [(t, s) for t, _, s in growth_entries(NOW, 10, -GIB)]
        self.assertEqual(project_days_to_full(pts, 10 * GIB, NOW), math.inf)

    def test_projection_insufficient(self):
        pts = [(t, s) for t, _, s in growth_entries(NOW, 2, GIB)]
        self.assertIsNone(project_days_to_full(pts, 10 * GIB, NOW))
        one_day = [(NOW - DAY, GIB), (NOW - DAY // 2, 2 * GIB), (NOW, 3 * GIB)]
        self.assertIsNone(project_days_to_full(one_day, 10 * GIB, NOW))

    def test_projection_window_excludes_old_points(self):
        # Croissance forte il y a un mois, plate dans la fenêtre de 14 j.
        old = [(NOW - (40 - i) * DAY, i * 100 * GIB) for i in range(5)]
        recent = [(t, 500 * GIB) for t, _, _ in growth_entries(NOW, 10, 0)]
        self.assertEqual(project_days_to_full(old + recent, 10 * GIB, NOW), math.inf)


class TestEvalReplication(unittest.TestCase):
    def test_replication_fresh_ok(self):
        # 2 h, +1 Gio/j, 400 Gio libres -> projection 400 j.
        entries = growth_entries(NOW - 2 * 3600, 10, GIB)
        c = eval_replication(entries, 400 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "ok", c["detail"])

    def test_replication_stale_crit(self):
        entries = growth_entries(NOW - 37 * 3600, 10, GIB)
        c = eval_replication(entries, 400 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "crit")

    def test_replication_never_crit(self):
        c = eval_replication([], 400 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "crit")
        self.assertIn("aucun succès", c["detail"])

    def test_replication_log_unreadable_unknown(self):
        c = eval_replication(None, 400 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "unknown")

    def test_replication_projection_warn(self):
        entries = growth_entries(NOW - 2 * 3600, 10, GIB)
        c = eval_replication(entries, 30 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "warn")

    def test_replication_projection_unknown(self):
        entries = growth_entries(NOW - 2 * 3600, 2, GIB)
        c = eval_replication(entries, 400 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "unknown")

    def test_replication_free_unknown(self):
        # Espace libre inconnu (/srv/data non monté) : pas de projection, unknown.
        entries = growth_entries(NOW - 2 * 3600, 10, GIB)
        c = eval_replication(entries, None, NOW, 36, 60)
        self.assertEqual(c["status"], "unknown")

    def test_replication_flat_ok_json_safe(self):
        # Pente nulle : projection infinie, servie comme null (JSON strict).
        entries = growth_entries(NOW - 2 * 3600, 10, 0)
        c = eval_replication(entries, 400 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "ok")
        self.assertIsNone(c["value"]["days_to_full"])

    def test_replication_future_success_unknown(self):
        # Horloge qui a sauté : un succès daté du futur n'est pas une preuve de fraîcheur.
        entries = growth_entries(NOW + 3 * DAY, 10, GIB)
        c = eval_replication(entries, 400 * GIB, NOW, 36, 60)
        self.assertEqual(c["status"], "unknown")

    def test_replication_value(self):
        entries = growth_entries(NOW - 2 * 3600, 10, GIB)
        c = eval_replication(entries, 400 * GIB, NOW, 36, 60)
        for key in ("last_success", "snapshots", "size", "days_to_full"):
            self.assertIn(key, c["value"])
        self.assertEqual(c["value"]["last_success"], NOW - 2 * 3600)
        self.assertEqual(c["value"]["snapshots"], 38)
        self.assertEqual(c["value"]["size"], 109 * GIB)
        self.assertAlmostEqual(c["value"]["days_to_full"], 400.0, places=1)


if __name__ == "__main__":
    unittest.main()
