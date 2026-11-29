"""Tests collect(), sondes, write_state_atomic() et main() de scripts/nas_health.py.

Aucune sonde réelle : FakeProbes sert les fixtures sous test/fixtures/nas_health/,
et les méthodes de Probes qui lancent un sous-processus sont testées avec un
exécuteur factice. Rien ne lit /proc ni /sys, aucun sous-processus n'est lancé.
Fichiers temporaires dans tempfile, aucun état global modifié.
"""

import copy
import gzip
import io
import signal
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
FIX = os.path.join(ROOT, "test", "fixtures", "nas_health")

from nas_health import (  # noqa: E402
    DEFAULTS,
    Probes,
    collect,
    is_watched_top_dir,
    load_config,
    main,
    parse_rootfs_log,
    run_bounded,
    smartctl_output_usable,
    write_state_atomic,
)


def local_epoch(s):
    return int(time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S")))


# Quelques heures après la dernière ligne de succès de repliquer.log.
NOW = local_epoch("2026-11-28 12:00:00")
DAY = 86400
SHA = "d" * 64
DEST = "/usr/local/sbin/nas-health"


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


MDSTAT = fixture("mdstat_clean.txt")
DMESG = fixture("dmesg_boot.txt")
SMART = fixture("smartctl_sda.txt")
MOUNTS = fixture("mounts.txt")
TUNE2FS = fixture("tune2fs_md0.txt")
REPL = fixture("repliquer.log")

DEVICES = ("sda", "sdb", "sdc", "sdd")
EXPECTED = {"raid", "scrub", "smartd", "space./", "space./srv/data", "replication.pugin",
            "replication.snapshots", "freshness.pugin", "rootfs_backup", "filesystems", "ata_errors", "clock",
            "notify_config", "drift"} | {f"smart.{d}" for d in DEVICES}


def stamp(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


class FakeProbes:
    """Sondes servies par les fixtures ; compte les appels coûteux."""

    def __init__(self):
        self.smart_calls = []
        self.mtime_calls = []
        self.tops = ["pugin"]
        self.mtimes = {}
        self.smart_text = {d: SMART for d in DEVICES}

    def mdstat(self):
        return MDSTAT

    def sync_action(self):
        return "idle"

    def last_sync_action(self):
        return "none"

    def mismatch_cnt(self):
        return 0

    def dmesg(self):
        return DMESG

    def btime(self):
        return NOW - 3 * DAY

    def smartctl(self, dev):
        self.smart_calls.append(dev)
        return self.smart_text[dev]

    def smartd_running(self):
        return True

    def ntp_running(self):
        return True

    def mounts(self):
        return MOUNTS

    def statvfs(self, mount):
        # 50 % utilisés, ~1,4 Tio libres : projection de réplication bien au-delà de 60 j.
        return SimpleNamespace(f_frsize=4096, f_blocks=730_000_000,
                               f_bfree=365_000_000, f_bavail=365_000_000)

    def tune2fs(self, device):
        return TUNE2FS

    def replication_log(self):
        return REPL

    def snapshot_names(self):
        # Gels de figer-depot : la veille et le jour de NOW.
        return [time.strftime("%Y-%m-%d", time.localtime(NOW - d * DAY)) for d in (1, 0)]

    def notify_conf(self):
        return 'DISCORD_WEBHOOK="configure"\n'

    def rootfs_log(self):
        return f"{stamp(NOW - 2 * DAY)} OK /srv/data/.nas-rootfs/rootfs.tar.gz 812M\n"

    def manifest(self):
        return f"commit {'0' * 40}\ndirty 0\n{SHA}  {DEST}\n"

    def sha256(self, path):
        return SHA if path == DEST else None

    def top_dirs(self):
        return list(self.tops)

    def newest_mtime(self, path):
        self.mtime_calls.append(path)
        return self.mtimes.get(os.path.basename(path), NOW - DAY)


def prev_with_scrub(last_completed=NOW - 10 * DAY, in_check=False):
    return {"version": 1, "generated_at": NOW - 300, "status": "ok", "checks": {},
            "memo": {"scrub": {"observing_since": NOW - 50 * DAY, "in_check": in_check,
                               "last_completed": last_completed}}}


def quiet():
    """Flux de sortie de main() captés, pour ne pas polluer la sortie des tests."""
    return {"out": io.StringIO(), "err": io.StringIO()}


def raise_(exc):
    def f(*_a, **_k):
        raise exc
    return f


class TestCollect(unittest.TestCase):
    def test_all_ok_from_fixtures(self):
        s = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW)
        self.assertEqual(set(s["checks"]), EXPECTED)
        bad = {k: c["detail"] for k, c in s["checks"].items() if c["status"] != "ok"}
        self.assertEqual(bad, {})
        self.assertEqual(s["status"], "ok")
        self.assertEqual(s["version"], 1)
        self.assertEqual(s["generated_at"], NOW)
        json.dumps(s, allow_nan=False)

    def test_probe_exception_gives_unknown_others_intact(self):
        p = FakeProbes()
        p.smartctl = lambda dev: (_ for _ in ()).throw(subprocess.TimeoutExpired("smartctl", 60))
        s = collect(None, p, load_config(None), NOW, force=True)
        self.assertEqual(s["checks"]["smart.sda"]["status"], "unknown")
        self.assertIn("TimeoutExpired", s["checks"]["smart.sda"]["detail"])
        self.assertEqual(s["checks"]["raid"]["status"], "ok")
        self.assertEqual(s["checks"]["space./srv/data"]["status"], "ok")

    def test_every_probe_raising_still_collects(self):
        p = FakeProbes()
        for name in ("mdstat", "sync_action", "last_sync_action", "mismatch_cnt", "dmesg",
                     "btime", "smartctl", "smartd_running", "ntp_running", "mounts",
                     "statvfs", "tune2fs", "replication_log", "snapshot_names", "notify_conf", "rootfs_log",
                     "manifest", "sha256", "top_dirs", "newest_mtime"):
            setattr(p, name, raise_(OSError(f"{name} en panne")))
        s = collect(None, p, load_config(None), NOW, force=True)
        self.assertIn("raid", s["checks"])
        for name, c in s["checks"].items():
            with self.subTest(check=name):
                self.assertNotEqual(c["status"], "ok", c["detail"])
        self.assertIn(s["status"], ("unknown", "crit"))
        json.dumps(s, allow_nan=False)

    def test_shared_probe_failure_isolated(self):
        p = FakeProbes()
        p.mounts = raise_(OSError("mounts illisible"))
        s = collect(prev_with_scrub(), p, load_config(None), NOW)
        for name in ("space./", "space./srv/data", "filesystems"):
            self.assertEqual(s["checks"][name]["status"], "unknown")
        self.assertEqual(s["checks"]["raid"]["status"], "ok")
        self.assertEqual(s["checks"]["clock"]["status"], "ok")

    def test_mdstat_read_failure_unknown_not_crit(self):
        p = FakeProbes()
        p.mdstat = raise_(OSError("Permission denied"))
        s = collect(None, p, load_config(None), NOW)
        self.assertEqual(s["checks"]["raid"]["status"], "unknown")
        self.assertIn("OSError", s["checks"]["raid"]["detail"])
        p.mdstat = lambda: None
        self.assertEqual(collect(None, p, load_config(None), NOW)["checks"]["raid"]["status"],
                         "unknown")

    def test_mdstat_without_md0_crit(self):
        p = FakeProbes()
        p.mdstat = lambda: "Personalities : \nunused devices: <none>\n"
        s = collect(None, p, load_config(None), NOW)
        self.assertEqual(s["checks"]["raid"]["status"], "crit")

    def test_mismatch_failure_keeps_raid_state(self):
        p = FakeProbes()
        p.mismatch_cnt = raise_(OSError("sysfs"))
        p.mdstat = lambda: MDSTAT.replace("[4/4] [UUUU]", "[4/3] [UUU_]")
        s = collect(None, p, load_config(None), NOW)
        self.assertEqual(s["checks"]["raid"]["status"], "crit")

    def test_expensive_reused_within_period(self):
        first = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW - 600)
        p = FakeProbes()
        s = collect(first, p, load_config(None), NOW)
        self.assertEqual(s["checks"]["smart.sda"], first["checks"]["smart.sda"])
        self.assertEqual(s["checks"]["freshness.pugin"], first["checks"]["freshness.pugin"])
        self.assertEqual(p.smart_calls, [])
        self.assertEqual(p.mtime_calls, [])
        # Les contrôles bon marché, eux, sont recalculés.
        self.assertEqual(s["checks"]["raid"]["checked_at"], NOW)

    def test_expensive_unknown_not_reused(self):
        # Un timeout passager ne doit pas figer smart.sda en unknown pour une heure.
        first = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW - 600)
        first["checks"]["smart.sda"] = {"status": "unknown", "value": None,
                                        "detail": "TimeoutExpired: smartctl", "checked_at": NOW - 600}
        p = FakeProbes()
        s = collect(first, p, load_config(None), NOW)
        self.assertEqual(p.smart_calls, ["sda"])
        self.assertEqual(s["checks"]["smart.sda"]["status"], "ok")

    def test_expensive_refreshed_after_period(self):
        first = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW - 4000)
        p = FakeProbes()
        s = collect(first, p, load_config(None), NOW)
        self.assertEqual(sorted(p.smart_calls), sorted(DEVICES))
        self.assertEqual(s["checks"]["smart.sda"]["checked_at"], NOW)
        self.assertEqual(len(p.mtime_calls), 1)

    def test_expensive_future_checked_at_refreshed(self):
        first = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW + 5 * DAY)
        p = FakeProbes()
        collect(first, p, load_config(None), NOW)
        self.assertEqual(sorted(p.smart_calls), sorted(DEVICES))

    def test_force_refreshes(self):
        first = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW - 600)
        p = FakeProbes()
        collect(first, p, load_config(None), NOW, force=True)
        self.assertEqual(sorted(p.smart_calls), sorted(DEVICES))
        self.assertEqual(len(p.mtime_calls), 1)

    def test_corrupt_prev_check_refreshed(self):
        first = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW - 600)
        first["checks"]["smart.sda"] = {"status": "bogus", "checked_at": NOW - 600}
        first["checks"]["smart.sdb"] = "pas un dict"
        p = FakeProbes()
        s = collect(first, p, load_config(None), NOW)
        self.assertEqual(sorted(p.smart_calls), ["sda", "sdb"])
        self.assertEqual(s["checks"]["smart.sda"]["status"], "ok")

    def test_rebaseline_clears_baseline(self):
        prev = prev_with_scrub()
        prev["memo"]["smart_baseline"] = {d: {"5": 0, "199": 0} for d in DEVICES}
        p = FakeProbes()
        p.smart_text["sda"] = SMART.replace(
            "Pre-fail  Always       -       0\n  7", "Pre-fail  Always       -       3\n  7")
        s = collect(prev, p, load_config(None), NOW, force=True)
        self.assertEqual(s["checks"]["smart.sda"]["status"], "warn")
        s = collect(prev, p, load_config(None), NOW, rebaseline_smart=True)
        self.assertEqual(s["checks"]["smart.sda"]["status"], "ok")
        self.assertEqual(s["memo"]["smart_baseline"]["sda"]["5"], 3)
        # rebaseline implique force : tous les disques relus.
        self.assertEqual(sorted(p.smart_calls), sorted(DEVICES + DEVICES))

    def test_baseline_persists_across_runs(self):
        s1 = collect(None, FakeProbes(), load_config(None), NOW - 4000)
        self.assertEqual(s1["memo"]["smart_baseline"]["sda"], {"5": 0, "199": 0})
        # Deuxième passage après la période : l'attribut 5 de sda passe à 3.
        # La base doit rester 0 (lue dans le memo) et le contrôle signaler la hausse.
        p = FakeProbes()
        p.smart_text["sda"] = SMART.replace(
            "Pre-fail  Always       -       0\n  7", "Pre-fail  Always       -       3\n  7")
        s2 = collect(s1, p, load_config(None), NOW)
        self.assertIn("sda", p.smart_calls)
        self.assertEqual(s2["memo"]["smart_baseline"]["sda"], {"5": 0, "199": 0})
        self.assertEqual(s2["checks"]["smart.sda"]["value"]["realloc"], 3)
        self.assertEqual(s2["checks"]["smart.sda"]["status"], "warn")
        self.assertIn("base 0", s2["checks"]["smart.sda"]["detail"])
        self.assertIsNot(s2["memo"]["smart_baseline"], s1["memo"]["smart_baseline"])

    def test_baseline_kept_when_check_reused(self):
        s1 = collect(None, FakeProbes(), load_config(None), NOW - 600)
        s2 = collect(s1, FakeProbes(), load_config(None), NOW)
        self.assertEqual(s2["memo"]["smart_baseline"], s1["memo"]["smart_baseline"])

    def test_prev_not_mutated(self):
        prev = prev_with_scrub(in_check=True)
        prev["memo"]["smart_baseline"] = {"sda": {"5": 0, "199": 0}}
        snapshot = copy.deepcopy(prev)
        collect(prev, FakeProbes(), load_config(None), NOW, rebaseline_smart=True)
        self.assertEqual(prev, snapshot)

    def test_freshness_ignores_lost_found(self):
        p = FakeProbes()
        p.tops = ["pugin", "lost+found"]
        s = collect(prev_with_scrub(), p, load_config(None), NOW)
        self.assertNotIn("freshness.lost+found", s["checks"])
        self.assertIn("freshness.pugin", s["checks"])
        self.assertEqual(p.mtime_calls, ["/srv/data/pugin"])
        self.assertEqual(s["status"], "ok")

    def test_is_watched_top_dir(self):
        for name in ("pugin", "photos", "lost+found.old", "Lost+Found"):
            self.assertTrue(is_watched_top_dir(name), name)
        for name in ("lost+found", ".nas-rootfs", ".", "..", ""):
            self.assertFalse(is_watched_top_dir(name), name)

    def test_freshness_per_top_dir(self):
        p = FakeProbes()
        p.tops = ["pugin", "photos"]
        p.mtimes = {"pugin": NOW - 40 * DAY, "photos": NOW - 40 * DAY}
        cfg = load_config("FRESHNESS_MAX_DAYS_photos=30\n")
        s = collect(prev_with_scrub(), p, cfg, NOW)
        self.assertEqual(s["checks"]["freshness.pugin"]["status"], "ok")
        self.assertEqual(s["checks"]["freshness.photos"]["status"], "warn")
        self.assertIn("/srv/data/photos", p.mtime_calls)

    def test_freshness_data_unmounted_unknown(self):
        first = collect(prev_with_scrub(), FakeProbes(), load_config(None), NOW - 600)
        p = FakeProbes()
        p.mounts = lambda: MOUNTS.replace("/dev/md0 /srv/data ext4 rw,noatime,stripe=384 0 0\n", "")
        s = collect(first, p, load_config(None), NOW)
        self.assertNotIn("freshness.pugin", s["checks"])
        self.assertEqual(s["checks"]["freshness"]["status"], "unknown")
        self.assertEqual(p.mtime_calls, [])
        self.assertEqual(s["checks"]["replication.pugin"]["status"], "unknown")

    def test_scrub_last_sync_action_from_sysfs(self):
        p = FakeProbes()
        p.last_sync_action = lambda: "check"
        prev = prev_with_scrub(last_completed=None, in_check=True)
        s = collect(prev, p, load_config(None), NOW)
        self.assertEqual(s["memo"]["scrub"]["last_completed"], NOW)
        self.assertEqual(s["checks"]["scrub"]["status"], "ok")
        # Après un reboot, sysfs dit « none » : aucune fin inventée depuis prev.
        p.last_sync_action = lambda: "none"
        s = collect(prev, p, load_config(None), NOW)
        self.assertIsNone(s["memo"]["scrub"]["last_completed"])

    def test_scrub_interrupted_in_dmesg(self):
        p = FakeProbes()
        p.last_sync_action = lambda: "check"
        p.dmesg = lambda: DMESG + "[ 7200.000000] md: md0: data-check interrupted.\n"
        prev = prev_with_scrub(last_completed=None, in_check=True)
        s = collect(prev, p, load_config(None), NOW)
        self.assertIsNone(s["memo"]["scrub"]["last_completed"])

    def test_global_status_worst(self):
        p = FakeProbes()
        p.smartd_running = lambda: False                 # warn
        s = collect(prev_with_scrub(), p, load_config(None), NOW)
        self.assertEqual(s["status"], "warn")
        p.ntp_running = lambda: None                     # unknown passe devant warn
        s = collect(prev_with_scrub(), p, load_config(None), NOW)
        self.assertEqual(s["status"], "unknown")
        p.mdstat = lambda: MDSTAT.replace("[4/4] [UUUU]", "[4/3] [UUU_]")   # crit
        s = collect(prev_with_scrub(), p, load_config(None), NOW)
        self.assertEqual(s["status"], "crit")


class TestStateFile(unittest.TestCase):
    def test_write_state_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            write_state_atomic(path, {"version": 1, "status": "ok", "é": "ü"})
            write_state_atomic(path, {"version": 1, "status": "warn"})
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"version": 1, "status": "warn"})
            self.assertEqual(os.listdir(d), ["state.json"])
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)

    def test_write_state_atomic_failure_leaves_previous(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            write_state_atomic(path, {"version": 1, "status": "ok"})
            with self.assertRaises(ValueError):
                write_state_atomic(path, {"x": float("inf")})
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["status"], "ok")
            self.assertEqual(os.listdir(d), ["state.json"])

    def test_corrupt_previous_state_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "state.json")
            os.makedirs(os.path.dirname(path))
            with open(path, "w", encoding="utf-8") as f:
                f.write('{"vers')
            rc = main(["--state", path, "--config", os.path.join(d, "absent")],
                      probes=FakeProbes(), now=NOW, **quiet())
            self.assertEqual(rc, 0)
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            self.assertEqual(state["version"], 1)
            self.assertIn("raid", state["checks"])

    def test_main_creates_dir_and_reads_config(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "nas-health", "state.json")
            conf = os.path.join(d, "nas-health.default")
            with open(conf, "w", encoding="utf-8") as f:
                f.write("SMART_DEVICES=sda\n")
            rc = main(["--state", path, "--config", conf], probes=FakeProbes(), now=NOW, **quiet())
            self.assertEqual(rc, 0)
            self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o755)
            with open(path, encoding="utf-8") as f:
                checks = json.load(f)["checks"]
            self.assertIn("smart.sda", checks)
            self.assertNotIn("smart.sdb", checks)

    def test_main_crit_still_exit_zero(self):
        p = FakeProbes()
        p.mdstat = lambda: "Personalities : \n"
        with tempfile.TemporaryDirectory() as d:
            rc = main(["--state", os.path.join(d, "s.json"), "--config", os.path.join(d, "x")],
                      probes=p, now=NOW, **quiet())
            self.assertEqual(rc, 0)

    def test_main_write_failure_exit_one(self):
        with tempfile.TemporaryDirectory() as d:
            blocker = os.path.join(d, "fichier")
            with open(blocker, "w", encoding="utf-8"):
                pass
            rc = main(["--state", os.path.join(blocker, "state.json"),
                       "--config", os.path.join(d, "x")], probes=FakeProbes(), now=NOW, **quiet())
            self.assertEqual(rc, 1)


class TestCronFile(unittest.TestCase):
    def test_cron_uses_flock(self):
        with open(os.path.join(ROOT, "scripts", "nas", "nas-health.cron"), encoding="utf-8") as f:
            jobs = [line for line in f.read().splitlines() if line.startswith("*/5 ")]
        self.assertEqual(len(jobs), 1)
        self.assertIn("root flock -n /run/nas-health.lock nice -n 19 ionice -c3 "
                      "/usr/local/sbin/nas-health", jobs[0])


class FakePopen:
    """Processus factice : `outcomes` = réponses successives de communicate(),
    un tuple (stdout, stderr) ou une exception à lever."""

    def __init__(self, outcomes, returncode=0):
        self.outcomes = list(outcomes)
        self.returncode = None
        self.final_rc = returncode
        self.pid = 4242
        self.timeouts = []
        self.waited = False

    def communicate(self, timeout=None):
        self.timeouts.append(timeout)
        o = self.outcomes.pop(0)
        if isinstance(o, BaseException):
            raise o
        self.returncode = self.final_rc
        return o

    def wait(self, timeout=None):   # interdit : wait() sans borne fige le collecteur
        self.waited = True
        raise AssertionError("wait() appelé")


class TestRunBounded(unittest.TestCase):
    def make(self, proc):
        calls = {"popen": [], "killpg": []}

        def popen(cmd, **kw):
            calls["popen"].append((cmd, kw))
            return proc

        def killpg(pgid, sig):
            calls["killpg"].append((pgid, sig))
        return calls, popen, killpg

    def test_normal_completion(self):
        proc = FakePopen([("sortie", "")], returncode=4)
        calls, popen, killpg = self.make(proc)
        r = run_bounded(["smartctl", "-H"], timeout=60, capture_output=True, text=True,
                        errors="replace", popen=popen, killpg=killpg)
        self.assertIsInstance(r, subprocess.CompletedProcess)
        self.assertEqual((r.args, r.returncode, r.stdout, r.stderr),
                         (["smartctl", "-H"], 4, "sortie", ""))
        cmd, kw = calls["popen"][0]
        self.assertIs(kw["start_new_session"], True)
        self.assertEqual(kw["stdout"], subprocess.PIPE)
        self.assertEqual(kw["stderr"], subprocess.PIPE)
        self.assertIs(kw["text"], True)
        self.assertEqual(kw["errors"], "replace")
        self.assertEqual(proc.timeouts, [60])
        self.assertEqual(calls["killpg"], [])

    def test_timeout_kills_group_then_raises(self):
        proc = FakePopen([subprocess.TimeoutExpired("smartctl", 60), ("partiel", "")])
        calls, popen, killpg = self.make(proc)
        with self.assertRaises(subprocess.TimeoutExpired) as cm:
            run_bounded(["smartctl"], timeout=60, capture_output=True, text=True,
                        popen=popen, killpg=killpg)
        self.assertEqual(calls["killpg"], [(4242, signal.SIGKILL)])
        self.assertEqual(proc.timeouts, [60, 5])
        self.assertEqual(cm.exception.output, "partiel")
        self.assertFalse(proc.waited)

    def test_unkillable_process_abandoned(self):
        # État D : SIGKILL sans effet, le second communicate expire aussi.
        proc = FakePopen([subprocess.TimeoutExpired("smartctl", 60),
                          subprocess.TimeoutExpired("smartctl", 5)])
        calls, popen, killpg = self.make(proc)
        with self.assertRaises(subprocess.TimeoutExpired):
            run_bounded(["smartctl"], timeout=60, capture_output=True, text=True,
                        popen=popen, killpg=killpg)
        self.assertEqual(calls["killpg"], [(4242, signal.SIGKILL)])
        self.assertEqual(proc.timeouts, [60, 5])
        self.assertFalse(proc.waited)

    def test_group_already_gone(self):
        proc = FakePopen([subprocess.TimeoutExpired("dmesg", 60), ("", "")])

        def popen(cmd, **kw):
            return proc

        def killpg(pgid, sig):
            raise ProcessLookupError()
        with self.assertRaises(subprocess.TimeoutExpired):
            run_bounded(["dmesg"], timeout=60, capture_output=True, text=True,
                        popen=popen, killpg=killpg)

    def test_probes_default_runner(self):
        self.assertIs(Probes(load_config(None))._run_fn, run_bounded)


class TestDefaultFile(unittest.TestCase):
    def test_default_file_lists_every_key(self):
        # scripts/nas/nas-health.default : chaque clé de DEFAULTS commentée avec sa valeur.
        with open(os.path.join(ROOT, "scripts", "nas", "nas-health.default"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        assigns = "\n".join(line[1:] for line in lines
                            if line.startswith("#") and "=" in line and line[1:2].isupper())
        cfg = load_config(assigns)
        self.assertEqual({k: v for k, v in cfg.items() if not k.startswith("FRESHNESS_")},
                         DEFAULTS)
        self.assertIn("FRESHNESS_MAX_DAYS_pugin", cfg)


class TestSmartctlReturnCode(unittest.TestCase):
    def test_smartctl_output_usable(self):
        self.assertTrue(smartctl_output_usable(0))
        self.assertTrue(smartctl_output_usable(2))            # -n standby : disque en veille
        for rc in (8, 16, 32, 64, 128, 8 | 64, 248):          # bits 3 à 7 seuls
            self.assertTrue(smartctl_output_usable(rc), rc)
        for rc in (1, 3, 4, 2 | 8, 1 | 64, 4 | 32, -9, 256):  # bit 0, 1 ou 2 ; signal ; hors octet
            self.assertFalse(smartctl_output_usable(rc), rc)


def fake_runner(rc=0, out="", exc=None, calls=None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append((cmd, kw))
        if exc is not None:
            raise exc
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
    return run


class TestProbesReturnCodes(unittest.TestCase):
    def probes(self, **kw):
        return Probes(load_config(None), run=fake_runner(**kw))

    def test_smartctl_command_and_timeout(self):
        calls = []
        self.assertEqual(Probes(load_config(None), run=fake_runner(out=SMART, calls=calls))
                         .smartctl("sda"), SMART)
        cmd, kw = calls[0]
        self.assertEqual(cmd, ["smartctl", "-n", "standby", "-H", "-A", "/dev/sda"])
        self.assertEqual(kw.get("timeout"), 60)

    def test_smartctl_rc(self):
        self.assertEqual(self.probes(rc=2, out="Device is in STANDBY mode").smartctl("sda"),
                         "Device is in STANDBY mode")
        self.assertEqual(self.probes(rc=64, out=SMART).smartctl("sda"), SMART)
        self.assertIsNone(self.probes(rc=1, out=SMART[:100]).smartctl("sda"))
        self.assertIsNone(self.probes(rc=4, out=SMART).smartctl("sda"))
        self.assertIsNone(self.probes(
            exc=subprocess.TimeoutExpired("smartctl", 60)).smartctl("sda"))

    def test_smartctl_rejects_odd_device(self):
        with self.assertRaises(ValueError):
            self.probes(out=SMART).smartctl("../sda")

    def test_tune2fs_rc(self):
        self.assertEqual(self.probes(out=TUNE2FS).tune2fs("/dev/md0"), TUNE2FS)
        self.assertIsNone(self.probes(rc=1, out=TUNE2FS[:200]).tune2fs("/dev/md0"))
        self.assertIsNone(self.probes(
            exc=subprocess.TimeoutExpired("tune2fs", 60)).tune2fs("/dev/md0"))

    def test_dmesg_rc(self):
        self.assertEqual(self.probes(out=DMESG).dmesg(), DMESG)
        self.assertIsNone(self.probes(rc=1, out=DMESG[:50]).dmesg())
        self.assertIsNone(self.probes(exc=subprocess.TimeoutExpired("dmesg", 60)).dmesg())

    def test_pidof(self):
        self.assertIs(self.probes(rc=0, out="123\n").smartd_running(), True)
        self.assertIs(self.probes(rc=1).smartd_running(), False)
        self.assertIsNone(self.probes(rc=2).ntp_running())
        self.assertIsNone(self.probes(exc=subprocess.TimeoutExpired("pidof", 60)).ntp_running())


class TestRootfsLogRotation(unittest.TestCase):
    """Probes.rootfs_log() lit les générations de logrotate, pas le seul courant.

    /etc/logrotate.d/nas : backup-rootfs.log en monthly, rotate 2, compress,
    maxsize 1M. Le chemin est surchargé sur l'instance, jamais sur le module.
    """

    def probes_at(self, base):
        p = Probes(load_config(None), run=fake_runner())
        p.rootfs_log_path = base
        return p

    def test_ok_in_first_generation_after_monthly_rotation(self):
        # Constat du 2026-11-29 06:42 : courant vide, ligne OK dans .1.gz.
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "backup-rootfs.log")
            open(base, "w", encoding="utf-8").close()
            with gzip.open(base + ".1.gz", "wt", encoding="utf-8") as f:
                f.write("tar: ./sys: file changed as we read it\n"
                        "2026-11-28 22:20:34 OK rootfs-20261128-220517.tar.gz 1.8G\n")
            self.assertEqual(parse_rootfs_log(self.probes_at(base).rootfs_log()),
                             local_epoch("2026-11-28 22:20:34"))

    def test_ok_in_second_generation_after_maxsize_rotation(self):
        # Sauvegarde en échec qui dépasse maxsize 1M : rotation hors calendrier,
        # le dernier OK de la semaine précédente glisse dans .2.gz.
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "backup-rootfs.log")
            open(base, "w", encoding="utf-8").close()
            with gzip.open(base + ".2.gz", "wt", encoding="utf-8") as f:
                f.write("2026-11-21 03:42:10 OK rootfs-20261121-033000.tar.gz 1.8G\n")
            with gzip.open(base + ".1.gz", "wt", encoding="utf-8") as f:
                f.write("tar: ./x: Cannot open: Input/output error\n" * 3
                        + "2026-11-28 03:31:02 ECHEC: tar a echoue (code 2)\n")
            self.assertEqual(parse_rootfs_log(self.probes_at(base).rootfs_log()),
                             local_epoch("2026-11-21 03:42:10"))


if __name__ == "__main__":
    unittest.main()
