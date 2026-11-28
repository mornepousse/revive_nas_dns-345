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
    parse_dmesg_check_interrupted,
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


class TestReviewFixes(unittest.TestCase):
    # I1 : scrub annulé
    def test_dmesg_check_interrupted(self):
        d = ("[ 10.0] md: md0: data-check interrupted.\n"
             "[ 50.0] md: md0: data-check interrupted.\n[ 60.0] md: md1: data-check interrupted.\n")
        self.assertEqual(parse_dmesg_check_interrupted(d, btime=1000), 1050)

    def test_dmesg_check_interrupted_none(self):
        self.assertIsNone(parse_dmesg_check_interrupted(fixture("dmesg_boot.txt"), btime=1000))
        self.assertIsNone(parse_dmesg_check_interrupted(None, btime=1000))

    def test_interrupted_transition_not_recorded(self):
        m = {"observing_since": 10, "in_check": True, "last_completed": 50}
        m2 = update_scrub_memo(m, "idle", "check", None, 1000, 900)
        self.assertEqual(m2["last_completed"], 50)
        self.assertFalse(m2["in_check"])

    def test_interrupted_older_than_done_recorded(self):
        m = {"observing_since": 10, "in_check": True, "last_completed": 50}
        m2 = update_scrub_memo(m, "idle", "check", 950, 1000, 900)
        self.assertEqual(m2["last_completed"], 1000)

    # I2 : last_sync_action vaut « none » après un boot
    def test_reboot_during_check_not_recorded(self):
        m = {"observing_since": 10, "in_check": True, "last_completed": None}
        m2 = update_scrub_memo(m, "idle", "none", None, 1000)
        self.assertIsNone(m2["last_completed"])
        self.assertFalse(m2["in_check"])

    # I7 : mémo mal typé
    def test_memo_bad_types_replaced(self):
        m = {"observing_since": None, "in_check": "yes", "last_completed": "5"}
        m2 = update_scrub_memo(m, "idle", "idle", None, 1000)
        self.assertEqual(m2, {"observing_since": 1000, "in_check": False, "last_completed": None})

    def test_memo_bool_is_not_epoch(self):
        m = {"observing_since": True, "in_check": False, "last_completed": False}
        m2 = update_scrub_memo(m, "idle", "idle", None, 1000)
        self.assertEqual(m2["observing_since"], 1000)
        self.assertIsNone(m2["last_completed"])

    # M5 : horodatages futurs
    def test_future_last_completed_ignored(self):
        m = {"observing_since": 10, "in_check": False, "last_completed": 1061}
        self.assertIsNone(update_scrub_memo(m, "idle", "idle", None, 1000)["last_completed"])

    def test_near_future_last_completed_kept(self):
        m = {"observing_since": 10, "in_check": False, "last_completed": 1060}
        self.assertEqual(update_scrub_memo(m, "idle", "idle", None, 1000)["last_completed"], 1060)

    def test_future_dmesg_done_ignored(self):
        m = {"observing_since": 10, "in_check": False, "last_completed": 500}
        self.assertEqual(update_scrub_memo(m, "idle", "idle", 1061, 1000)["last_completed"], 500)

    def test_eval_scrub_future_ignored(self):
        m = {"observing_since": NOW - 5 * DAY, "in_check": False, "last_completed": NOW + 61}
        self.assertEqual(eval_scrub(m, NOW, 40)["status"], "unknown")

    # Frontières
    def test_eval_scrub_exactly_40_days_ok(self):  # plan : « scrub > 40 j warn »
        m = {"observing_since": NOW - 100 * DAY, "in_check": False, "last_completed": NOW - 40 * DAY}
        self.assertEqual(eval_scrub(m, NOW, 40)["status"], "ok")
        m["last_completed"] -= 1
        self.assertEqual(eval_scrub(m, NOW, 40)["status"], "warn")

    def test_eval_scrub_never_exactly_40_days_unknown(self):
        m = {"observing_since": NOW - 40 * DAY, "in_check": False, "last_completed": None}
        self.assertEqual(eval_scrub(m, NOW, 40)["status"], "unknown")

    def test_mismatch_one_warn(self):
        self.assertEqual(eval_raid(parse_mdstat(CLEAN), 1, NOW)["status"], "warn")


if __name__ == "__main__":
    unittest.main()
