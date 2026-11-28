"""Tests de scripts/webui.py : /api/status servi depuis l'état du collecteur.

Le webui est importé comme module ; aucune sonde réelle, aucun fichier lu :
l'état est passé en texte, les mesures « live » sont factices.
"""

import json
import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import webui  # noqa: E402

NOW = 1_795_000_000
DEVICES = ["sda", "sdb", "sdc", "sdd"]
LEGACY = {"uptime", "temps", "fan", "load", "memory", "raid", "smart", "services"}
LIVE = {
    "uptime": "3d 4h 5m",
    "temps": {"board": 35.0, "soc": 60.2},
    "fan": {"rpm": 1200, "pwm": 128},
    "load": ["0.10", "0.20", "0.30"],
    "memory": {"total": 249, "used": 120, "pct": 48},
    "services": [{"name": "SSH", "running": True}],
}


def check(status, value=None, detail="", at=NOW - 30):
    return {"status": status, "value": value, "detail": detail, "checked_at": at}


def smart_value(temp=31, health="PASSED"):
    return {"health": health, "temp": temp, "hours": 20000, "realloc": 0,
            "pending": 0, "offline_unc": 0, "crc": 0}


def raid_value(state="clean", progress=None):
    return {"state": state, "map": "UUUU", "devices": [4, 4], "action": None,
            "progress": progress, "mismatch_cnt": 0}


def state(status="ok", generated_at=NOW - 60, checks=None):
    if checks is None:
        checks = {"raid": check("ok", raid_value()),
                  "space./srv/data": check("ok", {"pct": 40, "total": 4000, "avail": 2400}),
                  "rootfs_backup": check("ok", NOW - 86400, "dernière sauvegarde il y a 1 j")}
        for i, dev in enumerate(DEVICES):
            checks[f"smart.{dev}"] = check("ok", smart_value(temp=30 + i))
    return {"version": 1, "generated_at": generated_at, "status": status, "checks": checks,
            "memo": {}}


def health_of(st):
    return webui.load_health(json.dumps(st), NOW)


class LoadHealthTests(unittest.TestCase):
    def test_load_health_fresh(self):
        h = health_of(state(status="warn"))
        self.assertEqual(h["status"], "warn")
        self.assertEqual(h["age"], 60)
        self.assertIn("raid", h["checks"])

    def test_load_health_missing_is_unknown(self):
        h = webui.load_health(None, NOW)
        self.assertEqual(h["status"], "unknown")
        self.assertEqual(h["checks"], {})

    def test_load_health_corrupt_is_unknown(self):
        h = webui.load_health('{"vers', NOW)
        self.assertEqual(h["status"], "unknown")

    def test_load_health_stale_is_unknown(self):
        h = health_of(state(generated_at=NOW - 901))
        self.assertEqual(h["status"], "unknown")
        self.assertEqual(h["age"], 901)
        self.assertIn("raid", h["checks"])  # restent fournis pour la page

    def test_load_health_future_is_unknown(self):
        h = health_of(state(generated_at=NOW + 3600))
        self.assertEqual(h["status"], "unknown")

    def test_load_health_bad_types_is_unknown(self):
        for text in ("[]", "null", '"ok"', json.dumps(state(generated_at="hier")),
                     json.dumps(state(generated_at=True)), json.dumps(state(status="vert"))):
            with self.subTest(text=text):
                self.assertEqual(webui.load_health(text, NOW)["status"], "unknown")


class LegacyTests(unittest.TestCase):
    def test_legacy_raid_mapping(self):
        expected = {"clean": "OK", "degraded": "DEGRADED", "inactive": "DEGRADED",
                    "syncing": "SYNCING", "missing": "MISSING"}
        for st, legacy in expected.items():
            with self.subTest(state=st):
                checks = {"raid": check("crit", raid_value(state=st))}
                self.assertEqual(webui.legacy_raid(health_of(state(checks=checks))), legacy)
        stale = state(generated_at=NOW - 901, checks={"raid": check("ok", raid_value())})
        self.assertEqual(webui.legacy_raid(health_of(stale)), "UNKNOWN")
        self.assertEqual(webui.legacy_raid(health_of(state(checks={}))), "UNKNOWN")
        unknown = state(checks={"raid": check("unknown", None, "mdstat illisible")})
        self.assertEqual(webui.legacy_raid(health_of(unknown)), "UNKNOWN")

    def test_smart_entries_keep_dev_health_temp(self):
        smart = webui.legacy_smart(health_of(state()), DEVICES)
        self.assertEqual([s["dev"] for s in smart], DEVICES)
        for s in smart:
            self.assertEqual(s["health"], "OK")
            int(s["temp"])
            for key in ("hours", "realloc", "pending", "offline_unc", "crc"):
                self.assertIsInstance(s[key], str)

    def test_stale_smart_has_no_temp(self):
        smart = webui.legacy_smart(health_of(state(generated_at=NOW - 901)), DEVICES)
        for s in smart:
            self.assertEqual(s["health"], "?")
            self.assertEqual(s["temp"], "")

    def test_smart_null_fields_tolerated(self):
        value = {"health": None, "temp": None, "hours": None, "realloc": None,
                 "pending": None, "offline_unc": None, "crc": None}
        checks = {"smart.sda": check("warn", value), "smart.sdb": check("crit", smart_value(
            health="FAILED"))}
        smart = webui.legacy_smart(health_of(state(checks=checks)), DEVICES)
        self.assertEqual(smart[0], {"dev": "sda", "health": "?", "temp": "", "hours": "",
                                    "realloc": "", "pending": "", "offline_unc": "", "crc": ""})
        self.assertEqual(smart[1]["health"], "FAIL")
        self.assertEqual(smart[2]["health"], "?")  # contrôle absent

    def test_payload_keeps_legacy_keys(self):
        payload = webui.api_payload(dict(LIVE), health_of(state()))
        self.assertLessEqual(LEGACY, set(payload))
        self.assertLessEqual({"health", "disks", "last_backup"}, set(payload))
        self.assertEqual(payload["raid"], "OK")
        self.assertEqual(payload["health"]["status"], "ok")
        self.assertEqual(payload["disks"][0]["mount"], "/srv/data")
        self.assertEqual(payload["disks"][0]["pct"], 40)
        self.assertIn("1 j", payload["last_backup"])
        json.dumps(payload, allow_nan=False)

    def test_malformed_checks_never_raise(self):
        broken = [
            [],
            "raid",
            {"raid": None, "smart.sda": 3, "space./": "x", "rootfs_backup": []},
            {"raid": check("ok", None), "smart.sda": check("ok", None),
             "space./": check("ok", None), "rootfs_backup": check("ok", None)},
            {"raid": check("ok", [1]), "smart.sda": check("ok", "PASSED"),
             "space./": check("ok", {"pct": "x"}), "rootfs_backup": check(None, "hier", None)},
            {"raid": {"value": {"state": ["clean"]}}, "smart.sda": {"status": [], "value": {}}},
        ]
        for checks in broken:
            with self.subTest(checks=checks):
                h = health_of(state(checks=checks))
                self.assertEqual(webui.legacy_raid(h), "UNKNOWN")
                self.assertEqual(len(webui.legacy_smart(h, DEVICES)), 4)
                payload = webui.api_payload(dict(LIVE), h)
                json.dumps(payload, allow_nan=False)


class BannerTests(unittest.TestCase):
    def test_banner_ok(self):
        out = webui.health_banner_html(health_of(state()))
        self.assertIn("OK", out)
        self.assertNotIn("<li", out)

    def test_banner_lists_non_ok_sorted_by_severity(self):
        checks = {"space./": check("warn", None, "87 % utilisés"),
                  "raid": check("crit", raid_value("degraded"), "md0 degraded"),
                  "scrub": check("unknown", None, "aucun scrub observé"),
                  "clock": check("ok", None, "horloge OK")}
        out = webui.health_banner_html(health_of(state(status="crit", checks=checks)))
        self.assertEqual(out.count("<li"), 3)
        for text in ("space./", "87 % utilisés", "raid", "md0 degraded", "scrub",
                     "aucun scrub observé"):
            self.assertIn(text, out)
        self.assertNotIn("horloge OK", out)
        self.assertLess(out.index("md0 degraded"), out.index("aucun scrub observé"))
        self.assertLess(out.index("aucun scrub observé"), out.index("87 % utilisés"))

    def test_banner_escapes_detail(self):
        checks = {"<b>x</b>": check("warn", None, "<script>alert(1)</script>")}
        out = webui.health_banner_html(health_of(state(status="warn", checks=checks)))
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", out)
        self.assertNotIn("<script>", out)
        self.assertNotIn("<b>x", out)

    def test_banner_unknown_state_says_why(self):
        out = webui.health_banner_html(webui.load_health(None, NOW))
        self.assertIn("état du collecteur absent ou périmé", out)
        stale = webui.health_banner_html(health_of(state(generated_at=NOW - 901)))
        self.assertIn("état du collecteur absent ou périmé", stale)

    def test_banner_status_whitelisted(self):
        h = {"status": '"><script>', "age": 0, "checks": {"x": {"status": "évil\"", "detail": 3}}}
        out = webui.health_banner_html(h)
        self.assertNotIn("<script>", out)
        self.assertNotIn('évil"', out)
        self.assertIn('class="health health-unknown"', out)

    def test_banner_malformed_checks_never_raise(self):
        for checks in ([], {"a": None}, {"a": {"status": ["crit"], "detail": None}}):
            with self.subTest(checks=checks):
                webui.health_banner_html({"status": "warn", "age": 0, "checks": checks})


if __name__ == "__main__":
    unittest.main()
