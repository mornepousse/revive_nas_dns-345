"""Tests du contrôle replication.snapshots de scripts/nas_health.py : les
instantanés datés que figer-depot pose dans SNAPSHOTS_DIR après chaque tirage
réussi (scripts/nas/figer-depot).

L'âge se lit dans le NOM (AAAA-MM-JJ, date locale du NAS), compté depuis minuit
local : cp -al préserve les dates du miroir, la mtime des répertoires ne dit
rien du moment du gel. Fichiers temporaires dans tempfile, aucun état global
modifié.
"""

import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from nas_health import (  # noqa: E402
    DEFAULTS,
    Probes,
    eval_snapshots,
    load_config,
    parse_snapshot_names,
)

HOUR = 3600


def midnight(day):
    return int(time.mktime(time.strptime(day, "%Y-%m-%d")))


def at(stamp):
    return int(time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S")))


class TestParseSnapshotNames(unittest.TestCase):
    def test_dated_names_only(self):
        names = ["2026-11-27", "2026-11-28", "2026-11-29.partiel", "a-garder",
                 "2026-13-01", "2026-11-3", "lost+found"]
        self.assertEqual(parse_snapshot_names(names),
                         [midnight("2026-11-27"), midnight("2026-11-28")])

    def test_sorted_and_none(self):
        self.assertEqual(parse_snapshot_names(["2026-11-28", "2026-11-01"]),
                         [midnight("2026-11-01"), midnight("2026-11-28")])
        self.assertIsNone(parse_snapshot_names(None))
        self.assertEqual(parse_snapshot_names([]), [])


class TestEvalSnapshots(unittest.TestCase):
    def test_fresh(self):
        # Gel du jour à 05:30, lu à 12:00.
        now = at("2026-11-28 12:00:00")
        c = eval_snapshots([midnight("2026-11-27"), midnight("2026-11-28")], now, 48)
        self.assertEqual(c["status"], "ok", c["detail"])
        self.assertEqual(c["value"], {"newest": midnight("2026-11-28"), "count": 2})
        self.assertIn("2026-11-28", c["detail"])
        self.assertIn("2 conservés", c["detail"])

    def test_one_missed_night_still_ok(self):
        # Gel de la veille, celui du jour pas encore fait (ou manqué) : < 48 h.
        now = at("2026-11-29 23:59:00")
        self.assertEqual(eval_snapshots([midnight("2026-11-28")], now, 48)["status"], "ok")

    def test_stale_warns(self):
        now = at("2026-11-30 00:00:01")
        c = eval_snapshots([midnight("2026-11-28")], now, 48)
        self.assertEqual(c["status"], "warn")
        self.assertIn("2026-11-28", c["detail"])

    def test_threshold_from_config(self):
        now = at("2026-11-29 01:00:00")
        self.assertEqual(eval_snapshots([midnight("2026-11-28")], now, 24)["status"], "warn")

    def test_none_and_empty(self):
        now = at("2026-11-28 12:00:00")
        self.assertEqual(eval_snapshots(None, now, 48)["status"], "unknown")
        c = eval_snapshots([], now, 48)
        self.assertEqual(c["status"], "warn")
        self.assertIsNone(c["value"])

    def test_future_is_unknown(self):
        now = at("2026-11-28 12:00:00")
        c = eval_snapshots([midnight("2026-11-30")], now, 48)
        self.assertEqual(c["status"], "unknown")


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(DEFAULTS["SNAPSHOTS_DIR"], "/srv/data/pugin/instantanes")
        self.assertEqual(DEFAULTS["SNAPSHOTS_MAX_HOURS"], 48)
        self.assertEqual(load_config("SNAPSHOTS_MAX_HOURS=72\n")["SNAPSHOTS_MAX_HOURS"], 72)


class TestProbe(unittest.TestCase):
    def probes(self, d):
        cfg = load_config(None)
        cfg["SNAPSHOTS_DIR"] = d
        return Probes(cfg)

    def test_lists_directories_only(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "2026-11-28"))
            os.mkdir(os.path.join(d, "2026-11-27"))
            open(os.path.join(d, "2026-11-26"), "w").close()   # fichier, pas un instantané
            self.assertEqual(sorted(self.probes(d).snapshot_names()), ["2026-11-27", "2026-11-28"])

    def test_missing_dir_is_empty(self):
        # Avant le premier gel, le répertoire n'existe pas : « aucun instantané », pas unknown.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.probes(os.path.join(d, "absent")).snapshot_names(), [])


if __name__ == "__main__":
    unittest.main()
