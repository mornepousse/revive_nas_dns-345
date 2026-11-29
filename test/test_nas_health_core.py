"""Tests du socle de scripts/nas_health.py : statuts, forme d'un contrôle,
lecture de /etc/default/nas-health.

Logique pure : aucun fichier lu ni écrit, aucun état global modifié.
"""

import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from nas_health import (  # noqa: E402
    DEFAULTS,
    SEVERITY,
    STATUSES,
    load_config,
    make_check,
    parse_defaults,
    worst,
)


class TestStatuses(unittest.TestCase):
    def test_statuses_and_severity(self):
        self.assertEqual(STATUSES, ("ok", "warn", "crit", "unknown"))
        self.assertEqual(SEVERITY, {"ok": 0, "warn": 1, "unknown": 2, "crit": 3})

    def test_worst_order(self):
        self.assertEqual(worst(["ok", "warn"]), "warn")
        self.assertEqual(worst(["warn", "unknown"]), "unknown")
        self.assertEqual(worst(["unknown", "crit"]), "crit")
        self.assertEqual(worst([]), "unknown")  # rien mesuré n'est pas « ok »

    def test_worst_accepts_iterator(self):
        self.assertEqual(worst(iter(["ok", "ok"])), "ok")

    def test_worst_rejects_bad_status(self):
        with self.assertRaises(ValueError):
            worst(["ok", "fine"])

    def test_make_check_shape(self):
        self.assertEqual(make_check("ok", 1, "d", 10),
                         {"status": "ok", "value": 1, "detail": "d", "checked_at": 10})

    def test_make_check_epoch_is_int(self):
        self.assertIs(type(make_check("ok", None, "", 10.7)["checked_at"]), int)

    def test_make_check_rejects_bad_status(self):
        with self.assertRaises(ValueError):
            make_check("fine", 1, "d", 10)


class TestConfig(unittest.TestCase):
    def test_parse_defaults(self):
        t = '# c\nSPACE_WARN_PCT=80\nFRESHNESS_MAX_DAYS_photos="30"\n\nBAD LINE\n'
        self.assertEqual(parse_defaults(t),
                         {"SPACE_WARN_PCT": "80", "FRESHNESS_MAX_DAYS_photos": "30"})

    def test_parse_defaults_single_quotes_and_comment(self):
        t = "SMART_DEVICES='sda sdb'\nSCRUB_MAX_DAYS=30 # un mois\n"
        self.assertEqual(parse_defaults(t), {"SMART_DEVICES": "sda sdb", "SCRUB_MAX_DAYS": "30"})

    def test_load_config_defaults_and_override(self):
        c = load_config("SPACE_WARN_PCT=80\n")
        self.assertEqual(c["SPACE_WARN_PCT"], 80)
        self.assertEqual(c["SPACE_CRIT_PCT"], 95)

    def test_load_config_none_gives_defaults(self):
        self.assertEqual(load_config(None), DEFAULTS)

    def test_load_config_does_not_mutate_defaults(self):
        before = dict(DEFAULTS)
        load_config("SPACE_WARN_PCT=80\nFRESHNESS_MAX_DAYS_photos=30\n")
        self.assertEqual(DEFAULTS, before)

    def test_load_config_bad_int_keeps_default(self):
        self.assertEqual(load_config("SPACE_WARN_PCT=abc\n")["SPACE_WARN_PCT"], 85)

    def test_load_config_freshness_converted(self):
        c = load_config('FRESHNESS_MAX_DAYS_photos="30"\nFRESHNESS_MAX_DAYS_films=x\n')
        self.assertEqual(c["FRESHNESS_MAX_DAYS_photos"], 30)
        self.assertNotIn("FRESHNESS_MAX_DAYS_films", c)

    def test_load_config_string_kept(self):
        c = load_config('SMART_DEVICES="sda sdb"\n')
        self.assertEqual(c["SMART_DEVICES"], "sda sdb")

    def test_defaults_values(self):
        expected = {
            "SPACE_WARN_PCT": 85, "SPACE_CRIT_PCT": 95, "SCRUB_MAX_DAYS": 40,
            "REPLICATION_MAX_HOURS": 36, "PROJECTION_MIN_DAYS": 60,
            "SNAPSHOTS_DIR": "/srv/data/pugin/instantanes", "SNAPSHOTS_MAX_HOURS": 48,
            "ROOTFS_BACKUP_MAX_DAYS": 8, "MIN_YEAR": 2026, "EXPENSIVE_PERIOD_S": 3600,
            "SMART_STALE_S": 86400, "SMART_DEVICES": "sda sdb sdc sdd",
            "DATA_MOUNT": "/srv/data", "DATA_DEVICE": "/dev/md0", "ROOT_DEVICE": "/dev/sda1",
        }
        self.assertEqual(DEFAULTS, expected)


if __name__ == "__main__":
    unittest.main()
