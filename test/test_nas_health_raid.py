"""Tests RAID et scrub de scripts/nas_health.py.

Les cas de panne sont fabriqués à partir de la fixture réelle mdstat_clean.txt
par remplacement de texte. Logique pure, aucun état global modifié.
"""

import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
FIX = os.path.join(ROOT, "test", "fixtures", "nas_health")

from nas_health import (  # noqa: E402
    eval_raid,
    eval_scrub,
    parse_dmesg_check_done,
    parse_mdstat,
    update_scrub_memo,
)

NOW = 1_795_000_000
DAY = 86400


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


CLEAN = fixture("mdstat_clean.txt")
CHUNK_LINE = "algorithm 2 [4/4] [UUUU]\n"


def with_action(line):
    """mdstat propre avec une ligne de progression insérée après [n/m] [U…]."""
    return CLEAN.replace(CHUNK_LINE, CHUNK_LINE + "      " + line + "\n")


class TestMdstat(unittest.TestCase):
    def test_clean(self):
        md = parse_mdstat(CLEAN)
        self.assertEqual(md["state"], "clean")
        self.assertEqual(md["map"], "UUUU")
        self.assertEqual(md["devices"], [4, 4])
        self.assertIsNone(md["action"])
        self.assertIsNone(md["progress"])
        chk = eval_raid(md, 0, NOW)
        self.assertEqual(chk["status"], "ok")
        self.assertEqual(chk["checked_at"], NOW)
        self.assertEqual(chk["value"], {"state": "clean", "map": "UUUU", "devices": [4, 4],
                                        "action": None, "progress": None, "mismatch_cnt": 0})

    def test_degraded(self):
        md = parse_mdstat(CLEAN.replace("[4/4] [UUUU]", "[4/3] [UUU_]"))
        self.assertEqual(md["state"], "degraded")
        self.assertEqual(md["map"], "UUU_")
        self.assertEqual(md["devices"], [4, 3])
        self.assertEqual(eval_raid(md, 0, NOW)["status"], "crit")

    def test_degraded_with_recovery_stays_crit(self):
        text = CLEAN.replace("[4/4] [UUUU]", "[4/3] [UUU_]").replace(
            CHUNK_LINE.replace("[4/4] [UUUU]", "[4/3] [UUU_]"),
            CHUNK_LINE.replace("[4/4] [UUUU]", "[4/3] [UUU_]")
            + "      [==>..................]  recovery = 12.6% (1/2) finish=99.0min speed=1K/sec\n")
        md = parse_mdstat(text)
        self.assertEqual(md["state"], "degraded")
        self.assertEqual(md["action"], "recovery")
        self.assertEqual(eval_raid(md, 0, NOW)["status"], "crit")

    def test_missing(self):
        text = "Personalities : [raid5]\nunused devices: <none>\n"
        self.assertIsNone(parse_mdstat(text))
        chk = eval_raid(None, None, NOW)
        self.assertEqual(chk["status"], "crit")
        self.assertEqual(chk["value"]["state"], "missing")

    def test_other_array_not_taken(self):
        self.assertIsNone(parse_mdstat(CLEAN.replace("md0 :", "md10 :")))

    def test_inactive(self):
        text = ("Personalities : [raid5]\n"
                "md0 : inactive sdb1[1](S) sdc1[2](S)\n"
                "      1953524736 blocks super 1.2\n\nunused devices: <none>\n")
        md = parse_mdstat(text)
        self.assertEqual(md["state"], "inactive")
        self.assertEqual(eval_raid(md, None, NOW)["status"], "crit")

    def test_recovery(self):
        md = parse_mdstat(with_action(
            "[==>..................]  recovery = 12.6% (123/456) finish=100.0min speed=1000K/sec"))
        self.assertEqual(md["state"], "syncing")
        self.assertEqual(md["action"], "recovery")
        self.assertEqual(md["progress"], "12.6%")
        self.assertEqual(eval_raid(md, 0, NOW)["status"], "warn")

    def test_resync(self):
        md = parse_mdstat(with_action("[>....................]  resync =  0.4% (1/2) finish=9min speed=1K/sec"))
        self.assertEqual(md["state"], "syncing")
        self.assertEqual(md["progress"], "0.4%")
        self.assertEqual(eval_raid(md, 0, NOW)["status"], "warn")

    def test_check_running_is_ok(self):
        md = parse_mdstat(with_action("[=>...................]  check =  5.0% (1/2) finish=300min speed=1K/sec"))
        self.assertEqual(md["state"], "clean")
        chk = eval_raid(md, 0, NOW)
        self.assertEqual(chk["status"], "ok")
        self.assertEqual(chk["value"]["action"], "check")
        self.assertEqual(chk["value"]["progress"], "5.0%")

    def test_mismatch(self):
        self.assertEqual(eval_raid(parse_mdstat(CLEAN), 8, NOW)["status"], "warn")

    def test_mismatch_unreadable_is_unknown(self):
        self.assertEqual(eval_raid(parse_mdstat(CLEAN), None, NOW)["status"], "unknown")

    def test_mdstat_unreadable(self):
        # Texte vide : pas de md0. Distinguer « lecture échouée » (unknown) de
        # « md0 absent » (crit) revient à collect (Tâche 10).
        self.assertIsNone(parse_mdstat(""))


class TestScrub(unittest.TestCase):
    def test_dmesg_check_done(self):
        d = "[ 1000.5] md: data-check of RAID array md0\n[ 9000.0] md: md0: data-check done.\n"
        self.assertEqual(parse_dmesg_check_done(d, btime=1_700_000_000), 1_700_009_000)

    def test_dmesg_last_done_wins(self):
        d = "[ 10.0] md: md0: data-check done.\n[ 50.0] md: md0: data-check done.\n"
        self.assertEqual(parse_dmesg_check_done(d, btime=1000), 1050)

    def test_dmesg_interrupted_not_counted(self):
        d = "[ 1000.5] md: data-check of RAID array md0\n[ 9000.0] md: md0: data-check interrupted.\n"
        self.assertIsNone(parse_dmesg_check_done(d, btime=1_700_000_000))

    def test_dmesg_boot_fixture_has_none(self):
        self.assertIsNone(parse_dmesg_check_done(fixture("dmesg_boot.txt"), btime=1_700_000_000))

    def test_dmesg_none(self):
        self.assertIsNone(parse_dmesg_check_done(None, btime=1_700_000_000))

    def test_scrub_transition_recorded(self):
        m = update_scrub_memo(None, "check", "none", None, 100)
        self.assertEqual(m["observing_since"], 100)
        self.assertTrue(m["in_check"])
        m = update_scrub_memo(m, "idle", "check", None, 200)
        self.assertEqual(m["last_completed"], 200)
        self.assertFalse(m["in_check"])
        self.assertEqual(m["observing_since"], 100)

    def test_scrub_idle_check_without_seen_run_not_recorded(self):
        m = update_scrub_memo(None, "idle", "check", None, 100)
        self.assertIsNone(m["last_completed"])
        self.assertFalse(m["in_check"])

    def test_scrub_memo_not_mutated(self):
        m = update_scrub_memo(None, "check", "idle", None, 100)
        snapshot = dict(m)
        update_scrub_memo(m, "idle", "check", None, 200)
        self.assertEqual(m, snapshot)

    def test_scrub_dmesg_newer_wins(self):
        m = {"observing_since": 10, "in_check": False, "last_completed": 500}
        self.assertEqual(update_scrub_memo(m, "idle", "idle", 900, 1000)["last_completed"], 900)

    def test_scrub_dmesg_older_ignored(self):
        m = {"observing_since": 10, "in_check": False, "last_completed": 500}
        self.assertEqual(update_scrub_memo(m, "idle", "idle", 300, 1000)["last_completed"], 500)

    def test_scrub_unreadable_action_keeps_memo(self):
        m = {"observing_since": 10, "in_check": True, "last_completed": None}
        self.assertEqual(update_scrub_memo(m, None, "check", None, 1000), m)

    def test_eval_scrub_recent_ok(self):
        m = {"observing_since": NOW - 100 * DAY, "in_check": False, "last_completed": NOW - 10 * DAY}
        chk = eval_scrub(m, NOW, 40)
        self.assertEqual(chk["status"], "ok")
        self.assertEqual(chk["checked_at"], NOW)

    def test_eval_scrub_old_warn(self):
        m = {"observing_since": NOW - 100 * DAY, "in_check": False, "last_completed": NOW - 41 * DAY}
        self.assertEqual(eval_scrub(m, NOW, 40)["status"], "warn")

    def test_eval_scrub_never_short_observation_unknown(self):
        m = {"observing_since": NOW - 5 * DAY, "in_check": False, "last_completed": None}
        self.assertEqual(eval_scrub(m, NOW, 40)["status"], "unknown")

    def test_eval_scrub_never_long_observation_warn(self):
        m = {"observing_since": NOW - 41 * DAY, "in_check": False, "last_completed": None}
        self.assertEqual(eval_scrub(m, NOW, 40)["status"], "warn")


if __name__ == "__main__":
    unittest.main()
