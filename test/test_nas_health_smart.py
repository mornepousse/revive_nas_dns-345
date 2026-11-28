"""Tests SMART et smartd de scripts/nas_health.py.

Cas fabriqués à partir de la fixture réelle smartctl_sda.txt (smartctl -AH,
sans numéro de série). Logique pure, aucun état global modifié.
"""

import os
import re
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
FIX = os.path.join(ROOT, "test", "fixtures", "nas_health")

from nas_health import eval_smart, eval_smartd, parse_smartctl  # noqa: E402

NOW = 1_795_000_000
HOUR = 3600
STALE = 86400

with open(os.path.join(FIX, "smartctl_sda.txt"), encoding="utf-8") as _f:
    SDA = _f.read()


def with_raw(text, attr_id, raw):
    """Remplace la valeur brute (10e colonne et suite) de l'attribut attr_id."""
    rx = re.compile(r"^(\s*%d\s+(?:\S+\s+){8})\S.*$" % attr_id, re.MULTILINE)
    out, n = rx.subn(lambda m: m.group(1) + raw, text)
    assert n == 1, attr_id
    return out


class TestParse(unittest.TestCase):
    def test_parse_fixture(self):
        p = parse_smartctl(SDA)
        self.assertFalse(p["standby"])
        self.assertEqual(p["health"], "PASSED")
        for i in (5, 9, 190, 194, 197, 198, 199):
            self.assertIn(i, p["attrs"])
        self.assertEqual(p["attrs"][9], 33018)
        self.assertEqual(p["attrs"][5], 0)
        # Valeurs brutes réelles : « 30 (0 8 0 0 0) », « 0 0 0 », « 4487h+30m+49.258s »
        self.assertEqual(p["attrs"][194], 30)
        self.assertEqual(p["attrs"][188], 0)
        self.assertEqual(p["attrs"][240], 4487)

    def test_temp_with_minmax(self):
        p = parse_smartctl(with_raw(SDA, 194, "26 (Min/Max 18/40)"))
        self.assertEqual(p["attrs"][194], 26)
        chk, _ = eval_smart(p, None, None, NOW, STALE)
        self.assertEqual(chk["value"]["temp"], 26)

    def test_temp_falls_back_to_190(self):
        text = "\n".join(l for l in SDA.splitlines() if not l.startswith("194 "))
        p = parse_smartctl(with_raw(text, 190, "33 (Min/Max 20/35)"))
        chk, _ = eval_smart(p, None, None, NOW, STALE)
        self.assertEqual(chk["value"]["temp"], 33)

    def test_standby(self):
        self.assertEqual(parse_smartctl("smartctl 7.3\nDevice is in STANDBY mode, exit(2)\n"),
                         {"standby": True})

    def test_empty_is_none(self):
        self.assertIsNone(parse_smartctl(""))
        self.assertIsNone(parse_smartctl(None))


class TestEval(unittest.TestCase):
    def test_value_shape(self):
        chk, _ = eval_smart(parse_smartctl(SDA), None, None, NOW, STALE)
        self.assertEqual(chk["value"], {"health": "PASSED", "temp": 30, "hours": 33018,
                                        "realloc": 0, "pending": 0, "offline_unc": 0, "crc": 0})
        self.assertEqual(chk["checked_at"], NOW)

    def test_failed_is_crit(self):
        text = SDA.replace("test result: PASSED", "test result: FAILED!")
        chk, _ = eval_smart(parse_smartctl(text), None, None, NOW, STALE)
        self.assertEqual(chk["status"], "crit")
        self.assertEqual(chk["value"]["health"], "FAILED")

    def test_pending_warn(self):
        chk, _ = eval_smart(parse_smartctl(with_raw(SDA, 197, "1")), None, None, NOW, STALE)
        self.assertEqual(chk["status"], "warn")

    def test_offline_unc_warn(self):
        chk, _ = eval_smart(parse_smartctl(with_raw(SDA, 198, "2")), None, None, NOW, STALE)
        self.assertEqual(chk["status"], "warn")

    def test_first_reading_sets_baseline_ok(self):
        text = with_raw(with_raw(SDA, 5, "8"), 199, "3")
        chk, base = eval_smart(parse_smartctl(text), None, None, NOW, STALE)
        self.assertEqual(chk["status"], "ok")
        self.assertEqual(base, {"5": 8, "199": 3})

    def test_realloc_above_baseline_warn(self):
        base = {"5": 0, "199": 0}
        chk, new = eval_smart(parse_smartctl(with_raw(SDA, 5, "3")), base, None, NOW, STALE)
        self.assertEqual(chk["status"], "warn")
        self.assertEqual(new, {"5": 0, "199": 0})
        self.assertEqual(base, {"5": 0, "199": 0})

    def test_crc_above_baseline_warn(self):
        base = {"5": 0, "199": 0}
        chk, new = eval_smart(parse_smartctl(with_raw(SDA, 199, "4")), base, None, NOW, STALE)
        self.assertEqual(chk["status"], "warn")
        self.assertEqual(new, base)

    def test_equal_to_baseline_ok(self):
        base = {"5": 3, "199": 4}
        text = with_raw(with_raw(SDA, 5, "3"), 199, "4")
        chk, new = eval_smart(parse_smartctl(text), base, None, NOW, STALE)
        self.assertEqual(chk["status"], "ok")
        self.assertEqual(new, base)

    def test_standby_reuses_prev(self):
        prev, _ = eval_smart(parse_smartctl(SDA), None, None, NOW - 2 * HOUR, STALE)
        base = {"5": 0, "199": 0}
        chk, new = eval_smart({"standby": True}, base, prev, NOW, STALE)
        self.assertEqual(chk, prev)
        self.assertEqual(chk["checked_at"], NOW - 2 * HOUR)
        self.assertEqual(new, base)

    def test_standby_stale_unknown(self):
        prev, _ = eval_smart(parse_smartctl(SDA), None, None, NOW - 25 * HOUR, STALE)
        chk, _ = eval_smart({"standby": True}, {"5": 0, "199": 0}, prev, NOW, STALE)
        self.assertEqual(chk["status"], "unknown")
        self.assertEqual(chk["checked_at"], NOW)

    def test_standby_no_prev_unknown(self):
        chk, new = eval_smart({"standby": True}, None, None, NOW, STALE)
        self.assertEqual(chk["status"], "unknown")
        self.assertIsNone(new)

    def test_unreadable_unknown(self):
        base = {"5": 0, "199": 0}
        chk, new = eval_smart(None, base, None, NOW, STALE)
        self.assertEqual(chk["status"], "unknown")
        self.assertEqual(new, base)

    def test_health_missing_unknown(self):
        text = "\n".join(l for l in SDA.splitlines() if "overall-health" not in l)
        chk, _ = eval_smart(parse_smartctl(text), None, None, NOW, STALE)
        self.assertEqual(chk["status"], "unknown")

    def test_smartd(self):
        self.assertEqual(eval_smartd(True, NOW)["status"], "ok")
        self.assertEqual(eval_smartd(False, NOW)["status"], "warn")
        self.assertEqual(eval_smartd(None, NOW)["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
