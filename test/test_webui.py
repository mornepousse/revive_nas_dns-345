"""Tests de scripts/webui.py : /api/status servi depuis l'état du collecteur.

Le webui est importé comme module ; aucune sonde réelle, aucun fichier lu :
l'état est passé en texte, les mesures « live » sont factices.
"""

import json
import os
import sys
import tempfile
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
        for i, dev in enumerate(DEVICES, NOW):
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
        smart = webui.legacy_smart(health_of(state()), DEVICES, NOW)
        self.assertEqual([s["dev"] for s in smart], DEVICES, NOW)
        for s in smart:
            self.assertEqual(s["health"], "OK")
            int(s["temp"])
            for key in ("hours", "realloc", "pending", "offline_unc", "crc"):
                self.assertIsInstance(s[key], str)

    def test_stale_smart_has_no_temp(self):
        smart = webui.legacy_smart(health_of(state(generated_at=NOW - 901)), DEVICES, NOW)
        for s in smart:
            self.assertEqual(s["health"], "?")
            self.assertEqual(s["temp"], "")

    def test_smart_null_fields_tolerated(self):
        value = {"health": None, "temp": None, "hours": None, "realloc": None,
                 "pending": None, "offline_unc": None, "crc": None}
        checks = {"smart.sda": check("warn", value), "smart.sdb": check("crit", smart_value(
            health="FAILED"))}
        smart = webui.legacy_smart(health_of(state(checks=checks)), DEVICES, NOW)
        self.assertEqual(smart[0], {"dev": "sda", "health": "?", "temp": "", "hours": "",
                                    "realloc": "", "pending": "", "offline_unc": "", "crc": ""})
        self.assertEqual(smart[1]["health"], "FAIL")
        self.assertEqual(smart[2]["health"], "?")  # contrôle absent

    def test_payload_keeps_legacy_keys(self):
        payload = webui.api_payload(dict(LIVE), health_of(state()), NOW)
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
                self.assertEqual(len(webui.legacy_smart(h, DEVICES, NOW)), 4)
                payload = webui.api_payload(dict(LIVE), h, NOW)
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

XSS = "<img src=x onerror=alert(1)>"
XSS_ESC = "&lt;img src=x onerror=alert(1)&gt;"


class SmartTempAgeTests(unittest.TestCase):
    """Température servie seulement si checked_at a au plus SMART_TEMP_MAX_AGE s."""

    def smart_at(self, checked_at):
        checks = {"smart.sda": check("ok", smart_value(temp=33), at=checked_at)}
        return webui.legacy_smart(health_of(state(checks=checks)), ["sda"], NOW)[0]

    def test_max_age_value(self):
        self.assertEqual(webui.SMART_TEMP_MAX_AGE, 4500)

    def test_recent_reading_temp_served(self):
        self.assertEqual(self.smart_at(NOW - 4400)["temp"], "33")

    def test_old_reading_temp_empty_health_kept(self):
        s = self.smart_at(NOW - 4600)
        self.assertEqual(s["temp"], "")
        self.assertEqual(s["health"], "OK")
        self.assertEqual(s["hours"], "20000")
        self.assertEqual(s["realloc"], "0")

    def test_non_int_checked_at_temp_empty(self):
        for at in ("hier", None, True, 1.5e9):
            with self.subTest(checked_at=at):
                s = self.smart_at(at)
                self.assertEqual(s["temp"], "")
                self.assertEqual(s["health"], "OK")

    def test_future_checked_at_temp_empty(self):
        self.assertEqual(self.smart_at(NOW + 61)["temp"], "")
        self.assertEqual(self.smart_at(NOW + 3600)["temp"], "")
        self.assertEqual(self.smart_at(NOW + 60)["temp"], "33")

    def test_payload_applies_rule(self):
        checks = {"smart.sda": check("ok", smart_value(temp=33), at=NOW - 4600)}
        payload = webui.api_payload(dict(LIVE), health_of(state(checks=checks)), NOW)
        self.assertEqual(payload["smart"][0]["temp"], "")


class RenderPiecesTests(unittest.TestCase):
    def test_smart_rows_escape_hours(self):
        row = {"dev": "sda", "health": "OK", "temp": "31", "hours": XSS, "realloc": "0",
               "pending": "", "offline_unc": "", "crc": ""}
        out = webui.smart_rows_html([row])
        self.assertNotIn("<img", out)
        self.assertIn(XSS_ESC, out)

    def test_smart_rows_escape_all_fields(self):
        row = {k: XSS for k in ("dev", "health", "temp", "hours", "realloc",
                                "pending", "offline_unc", "crc")}
        out = webui.smart_rows_html([row])
        self.assertNotIn("<img", out)

    def test_smart_rows_hours_formatted(self):
        row = {"dev": "sda", "health": "OK", "temp": "", "hours": "20000", "realloc": "0"}
        out = webui.smart_rows_html([row])
        self.assertIn("2y", out)
        self.assertIn("?°C", out)

    def test_raid_card_escapes_detail(self):
        checks = {"raid": check("warn", raid_value("syncing", "12.5%"), XSS)}
        out = webui.raid_card_html(health_of(state(checks=checks)))
        self.assertNotIn("<img", out)
        self.assertIn(XSS_ESC, out)
        self.assertIn("SYNCING", out)
        self.assertIn("12.5%", out)

    def test_last_backup_escaped(self):
        checks = {"rootfs_backup": check("warn", NOW - 86400 * 9, XSS)}
        out = webui.last_backup_html(health_of(state(checks=checks)))
        self.assertNotIn("<img", out)
        self.assertIn(XSS_ESC, out)


class FreshnessGuardTests(unittest.TestCase):
    """Échouent si _fresh_check est remplacé par checks.get(name)."""

    def checks(self, status="ok"):
        return {"space./srv/data": check(status, {"pct": 40, "total": 4000, "avail": 2400}),
                "rootfs_backup": check(status, NOW - 86400, "dernière sauvegarde il y a 1 j")}

    def test_raid_progress(self):
        def h(progress):
            return health_of(state(checks={"raid": check("warn", raid_value("syncing", progress))}))
        self.assertEqual(webui.raid_progress(h("45.2")), 45.2)
        self.assertEqual(webui.raid_progress(h("45.2%")), 45.2)
        for bad in ("abc%", "", "150%", None, 3):
            with self.subTest(progress=bad):
                self.assertIsNone(webui.raid_progress(h(bad)))
        stale = state(generated_at=NOW - 901,
                      checks={"raid": check("warn", raid_value("syncing", "45.2%"))})
        self.assertIsNone(webui.raid_progress(health_of(stale)))

    def test_disks_fresh_listed(self):
        self.assertEqual(len(webui.legacy_disks(health_of(state(checks=self.checks())))), 1)

    def test_disks_stale_empty(self):
        h = health_of(state(generated_at=NOW - 901, checks=self.checks()))
        self.assertEqual(webui.legacy_disks(h), [])

    def test_disks_unknown_check_skipped(self):
        h = health_of(state(checks=self.checks("unknown")))
        self.assertEqual(webui.legacy_disks(h), [])

    def test_last_backup_fresh(self):
        h = health_of(state(checks=self.checks()))
        self.assertEqual(webui.legacy_last_backup(h), "dernière sauvegarde il y a 1 j")

    def test_last_backup_stale_is_question_mark(self):
        h = health_of(state(generated_at=NOW - 901, checks=self.checks()))
        self.assertEqual(webui.legacy_last_backup(h), "?")

    def test_last_backup_unknown_is_question_mark(self):
        h = health_of(state(checks=self.checks("unknown")))
        self.assertEqual(webui.legacy_last_backup(h), "?")


class LoadHealthEdgeTests(unittest.TestCase):
    def test_nan_and_infinity_refused(self):
        base = json.dumps(state())
        for const in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(const=const):
                text = base.replace('"memo": {}', f'"memo": {{"x": {const}}}')
                self.assertIn(const, text)
                h = webui.load_health(text, NOW)
                self.assertEqual(h["status"], "unknown")
                self.assertEqual(h["checks"], {})

    def test_future_boundary(self):
        self.assertEqual(health_of(state(status="ok", generated_at=NOW + 60))["status"], "ok")
        self.assertEqual(health_of(state(status="ok", generated_at=NOW + 61))["status"],
                         "unknown")

    def test_stale_boundary(self):
        self.assertEqual(health_of(state(status="ok", generated_at=NOW - 900))["status"], "ok")


class ReadHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def path(self, name, data=None):
        p = os.path.join(self.tmp.name, name)
        if data is not None:
            with open(p, "wb") as f:
                f.write(data)
        return p

    def test_read_health_valid(self):
        p = self.path("state.json", json.dumps(state(status="warn")).encode())
        self.assertEqual(webui.read_health(NOW, p)["status"], "warn")

    def test_read_health_missing(self):
        h = webui.read_health(NOW, self.path("absent.json"))
        self.assertEqual(h["status"], "unknown")
        self.assertIsNone(h["age"])

    def test_read_health_invalid_utf8(self):
        h = webui.read_health(NOW, self.path("bad.json", b'{"status": "ok\xff\xfe"}'))
        self.assertEqual(h["status"], "unknown")

    def test_read_health_too_big(self):
        body = json.dumps(state(status="warn"))
        pad = 1_000_001 - len(body)
        big = body[:-1] + ', "pad": "' + "x" * pad + '"}'
        self.assertGreater(len(big.encode()), 1_000_000)
        h = webui.read_health(NOW, self.path("big.json", big.encode()))
        self.assertEqual(h["status"], "unknown")
        self.assertEqual(h["checks"], {})

    def test_read_health_at_limit_accepted(self):
        body = json.dumps(state(status="warn"))
        filler = 1_000_000 - len(body) - len(', "pad": ""')
        text = body[:-1] + ', "pad": "' + "x" * filler + '"}'
        self.assertEqual(len(text.encode()), 1_000_000)
        self.assertEqual(webui.read_health(NOW, self.path("ok.json", text.encode()))["status"],
                         "warn")

    def test_read_health_default_path(self):
        self.assertEqual(webui.read_health.__defaults__, (webui.HEALTH_STATE,))


if __name__ == "__main__":
    unittest.main()
