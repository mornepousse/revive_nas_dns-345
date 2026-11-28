#!/usr/bin/env python3
"""
DNS-345 NAS Web Dashboard — lightweight status page
No dependencies beyond Python 3 standard library.
Run: python3 webui.py [--port 8080]
"""

import http.server
import subprocess
import os
import time
import json
import argparse
import html

PORT = 8080


def run(cmd):
    """Run a shell command and return stdout."""
    try:
        return subprocess.check_output(cmd, shell=True, stderr=subprocess.DEVNULL, timeout=5).decode().strip()
    except Exception:
        return ""


def get_uptime():
    try:
        with open("/proc/uptime") as f:
            secs = int(float(f.read().split()[0]))
        days, r = divmod(secs, 86400)
        hours, r = divmod(r, 3600)
        mins, _ = divmod(r, 60)
        if days > 0:
            return f"{days}j {hours}h {mins}m"
        return f"{hours}h {mins}m"
    except Exception:
        return "?"


def get_load():
    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
            return parts[0], parts[1], parts[2]
    except Exception:
        return "?", "?", "?"


def get_memory():
    try:
        with open("/proc/meminfo") as f:
            info = {}
            for line in f:
                k, v = line.split(":")
                info[k.strip()] = int(v.strip().split()[0])
        total = info["MemTotal"] // 1024
        avail = info.get("MemAvailable", info.get("MemFree", 0)) // 1024
        used = total - avail
        pct = int(used * 100 / total) if total else 0
        return total, used, pct
    except Exception:
        return 0, 0, 0


def _find_hwmon(name):
    """Find hwmon path by chip name (e.g. 'lm75', 'kirkwood_thermal', 'gpio_fan')."""
    base = "/sys/class/hwmon"
    try:
        for entry in os.listdir(base):
            name_path = os.path.join(base, entry, "name")
            if os.path.exists(name_path):
                with open(name_path) as f:
                    if f.read().strip() == name:
                        return os.path.join(base, entry)
    except Exception:
        pass
    return None


def get_temperatures():
    """Read both temperature sensors: LM75 (board) and kirkwood_thermal (SoC)."""
    temps = {}
    # LM75 — board/ambient temperature
    hwmon = _find_hwmon("lm75")
    if hwmon:
        try:
            with open(os.path.join(hwmon, "temp1_input")) as f:
                temps["board"] = int(f.read().strip()) / 1000
        except Exception:
            pass
    # kirkwood_thermal — SoC internal temperature
    hwmon = _find_hwmon("kirkwood_thermal")
    if hwmon:
        try:
            with open(os.path.join(hwmon, "temp1_input")) as f:
                temps["soc"] = int(f.read().strip()) / 1000
        except Exception:
            pass
    return temps


def get_fan():
    """Read GPIO fan status from hwmon."""
    hwmon = _find_hwmon("gpio_fan")
    if not hwmon:
        return None
    fan = {}
    try:
        with open(os.path.join(hwmon, "fan1_input")) as f:
            fan["rpm"] = int(f.read().strip())
    except Exception:
        fan["rpm"] = None
    # Read current speed setting if available
    try:
        with open(os.path.join(hwmon, "pwm1")) as f:
            fan["pwm"] = int(f.read().strip())
    except Exception:
        fan["pwm"] = None
    return fan


def get_disks():
    lines = run("df -h /srv/data / 2>/dev/null").split("\n")
    disks = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) >= 6:
            disks.append({
                "dev": parts[0],
                "size": parts[1],
                "used": parts[2],
                "avail": parts[3],
                "pct": parts[4],
                "mount": parts[5],
            })
    return disks


def get_services():
    # pidof matche le nom de l'exécutable. Le dashboard tourne sous "python3"
    # (python3 /usr/local/bin/nas-dashboard.py), donc `pidof nas-dashboard` ne
    # rend jamais rien et la ligne se déclarait HS en permanence : on cherche
    # celui-là sur la ligne de commande complète.
    services = []
    checks = [
        ("SSH", "pidof sshd"),
        ("Samba", "pidof smbd"),
        ("NTP", "pidof ntpd"),
        ("SMART", "pidof smartd"),
        ("Dashboard", "pgrep -f nas-dashboard[.]py"),
    ]
    for name, cmd in checks:
        services.append({"name": name, "running": bool(run(cmd))})
    return services


def get_network():
    ip = run("hostname -I 2>/dev/null").split()
    hostname = run("hostname")
    return hostname, ip


# --- État du collecteur nas-health -------------------------------------------
# Le webui ne mesure plus RAID, SMART ni sauvegarde : il lit l'état écrit par
# nas_health.py (cron, toutes les 5 min). Il ne l'importe pas : seul le JSON
# fait foi, et tout ce qui en vient est traité comme non fiable (types compris).

HEALTH_STATE = "/var/lib/nas-health/state.json"
STATE_MAX_AGE = 900       # s : au-delà, l'état servi est périmé
FUTURE_TOLERANCE = 60     # s : un generated_at plus loin dans le futur = horloge fausse
# s : âge max d'une température SMART servie = période coûteuse (1 h) + 15 min.
# Un disque en veille garde son relevé précédent jusqu'à 24 h : sa température,
# elle, n'est plus présentée comme actuelle au-delà de cette borne.
SMART_TEMP_MAX_AGE = 4500
HEALTH_STATUSES = ("ok", "warn", "crit", "unknown")
SMART_DEVICES = ["sda", "sdb", "sdc", "sdd"]
_LEGACY_RAID = {"clean": "OK", "degraded": "DEGRADED", "inactive": "DEGRADED",
                "syncing": "SYNCING", "missing": "MISSING"}


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _reject_constant(name):
    raise ValueError(f"constante JSON non standard : {name}")


def load_health(text, now):
    """Texte de state.json -> {"status", "age", "checks"}. status vaut
    "unknown" si le texte est absent, illisible, mal typé, périmé ou daté du
    futur ; les checks lisibles restent fournis (pour la page). Ne lève jamais."""
    health = {"status": "unknown", "age": None, "checks": {}}
    if text is None:
        return health
    try:
        state = json.loads(text, parse_constant=_reject_constant)
    except Exception:
        return health
    if not isinstance(state, dict):
        return health
    checks = state.get("checks")
    if isinstance(checks, dict):
        health["checks"] = {str(k): v for k, v in checks.items() if isinstance(v, dict)}
    generated_at = state.get("generated_at")
    if not _is_int(generated_at):
        return health
    health["age"] = int(now) - generated_at
    status = state.get("status")
    if health_fresh(health) and status in HEALTH_STATUSES:
        health["status"] = status
    return health


def health_fresh(health):
    """Vrai si l'état a été lu, n'est pas périmé et n'est pas daté du futur."""
    age = health.get("age")
    return _is_int(age) and -FUTURE_TOLERANCE <= age <= STATE_MAX_AGE


HEALTH_MAX_BYTES = 1_000_000   # au-delà, state.json n'est pas un état du collecteur


def read_health(now, path=HEALTH_STATE):
    """Lit `path` (au plus HEALTH_MAX_BYTES octets) ; toute erreur de lecture,
    un UTF-8 invalide ou un fichier trop gros donnent un état absent."""
    try:
        with open(path, "rb") as f:
            data = f.read(HEALTH_MAX_BYTES + 1)
        text = data.decode("utf-8") if len(data) <= HEALTH_MAX_BYTES else None
    except (OSError, UnicodeDecodeError):
        text = None
    return load_health(text, now)


def _fresh_check(health, name):
    """Contrôle `name` d'un état frais dont le statut n'est pas unknown, sinon None."""
    if not health_fresh(health):
        return None
    c = health.get("checks", {}).get(name)
    if not isinstance(c, dict) or c.get("status") not in ("ok", "warn", "crit"):
        return None
    return c


def _value_dict(c):
    v = c.get("value") if c else None
    return v if isinstance(v, dict) else {}


def legacy_raid(health):
    """Ancienne valeur de /api/status["raid"] : OK, DEGRADED, SYNCING, MISSING, UNKNOWN."""
    state = _value_dict(_fresh_check(health, "raid")).get("state")
    return _LEGACY_RAID.get(state, "UNKNOWN") if isinstance(state, str) else "UNKNOWN"


def _str(x):
    """Valeur SMART en chaîne, comme avant ; "" pour null ou un type inattendu."""
    if _is_int(x):
        return str(x)
    return x if isinstance(x, str) else ""


def _temp_current(c, now):
    """Le relevé du contrôle date-t-il d'au plus SMART_TEMP_MAX_AGE s ?"""
    at = c.get("checked_at") if c else None
    return _is_int(at) and -FUTURE_TOLERANCE <= int(now) - at <= SMART_TEMP_MAX_AGE


def legacy_smart(health, devices, now):
    """Une entrée par disque, toujours (ha-monitoring.yaml prend `first`).
    Un état périmé ou un contrôle unknown donne health "?" et des champs vides.
    temp seule est vidée si checked_at n'est pas un entier, est dans le futur
    au-delà de FUTURE_TOLERANCE ou a plus de SMART_TEMP_MAX_AGE s."""
    out = []
    for dev in devices:
        c = _fresh_check(health, f"smart.{dev}")
        v = _value_dict(c)
        h = v.get("health")
        entry = {"dev": dev,
                 "health": {"PASSED": "OK", "FAILED": "FAIL"}.get(h, "?") if isinstance(h, str)
                 else "?"}
        for key in ("temp", "hours", "realloc", "pending", "offline_unc", "crc"):
            entry[key] = _str(v.get(key))
        if not _temp_current(c, now):
            entry["temp"] = ""
        out.append(entry)
    return out


def legacy_disks(health):
    """Contrôles space.<point> d'un état frais -> [{"mount","status","pct","total","avail"}]."""
    disks = []
    for name in sorted(health.get("checks", {})):
        if not name.startswith("space."):
            continue
        c = _fresh_check(health, name)
        v = _value_dict(c)
        if not c or not all(_is_int(v.get(k)) for k in ("pct", "total", "avail")):
            continue
        disks.append({"mount": name[len("space."):], "status": c["status"],
                      "pct": v["pct"], "total": v["total"], "avail": v["avail"]})
    return disks


def legacy_last_backup(health):
    """Détail du contrôle rootfs_backup, ou "?" s'il est absent, unknown ou périmé."""
    c = _fresh_check(health, "rootfs_backup")
    detail = c.get("detail") if c else None
    return detail if isinstance(detail, str) and detail else "?"


def raid_progress(health):
    """Avancement d'une resync/check en pourcentage (float), ou None."""
    p = _value_dict(_fresh_check(health, "raid")).get("progress")
    if not isinstance(p, str):
        return None
    try:
        pct = float(p.rstrip("%"))
    except ValueError:
        return None
    return pct if 0 <= pct <= 100 else None


def api_payload(live, health, now):
    """Charge de /api/status : mesures live + clés héritées tirées de l'état."""
    payload = dict(live)
    payload["raid"] = legacy_raid(health)
    payload["smart"] = legacy_smart(health, SMART_DEVICES, now)
    payload["disks"] = legacy_disks(health)
    payload["last_backup"] = legacy_last_backup(health)
    payload["health"] = {"status": health.get("status", "unknown"), "age": health.get("age"),
                         "checks": health.get("checks", {})}
    return payload


_SEVERITY = {"ok": 0, "warn": 1, "unknown": 2, "crit": 3}   # même ordre que nas_health


def _status(x):
    """Statut passé par liste blanche : sert de classe CSS, jamais interpolé tel quel."""
    return x if isinstance(x, str) and x in HEALTH_STATUSES else "unknown"


def health_banner_html(health):
    """Bandeau de synthèse : statut global, puis les contrôles non ok, du plus
    grave au moins grave. Tout texte venu de state.json est échappé."""
    status = _status(health.get("status"))
    lines = []
    if not health_fresh(health):
        lines.append('<p class="health-why">état du collecteur absent ou périmé</p>')
    checks = health.get("checks")
    items = []
    for name, c in (checks.items() if isinstance(checks, dict) else ()):
        if not isinstance(c, dict):
            continue
        st = _status(c.get("status"))
        if st == "ok":
            continue
        detail = c.get("detail")
        items.append((-_SEVERITY[st], str(name), st,
                      detail if isinstance(detail, str) else ""))
    if items:
        lines.append("<ul>")
        for _, name, st, detail in sorted(items):
            lines.append(f'<li class="sev-{st}"><span class="sev">{st.upper()}</span> '
                         f'<code>{html.escape(name)}</code> {html.escape(detail)}</li>')
        lines.append("</ul>")
    body = "\n    ".join(lines)
    return (f'<div class="health health-{status}">\n'
            f'    <div class="health-head">Santé : '
            f'<span class="health-status">{status.upper()}</span></div>\n'
            f'    {body}\n</div>')


def pct_to_int(pct_str):
    try:
        return int(pct_str.replace("%", ""))
    except Exception:
        return 0


def _esc(x):
    return html.escape(x if isinstance(x, str) else "")


def smart_rows_html(smart):
    """Lignes du tableau SMART ; tout champ venu de l'état est échappé."""
    rows = ""
    for s in smart:
        health, realloc, hours = s.get("health"), s.get("realloc"), s.get("hours")
        h_color = "#4caf50" if health == "OK" else "#f44336" if health == "FAIL" else "#999"
        r_color = "#4caf50" if realloc == "0" else "#f44336" if realloc else "#999"
        hours_str = ""
        if hours:
            try:
                h = int(hours)
                hours_str = f"{h // 24 // 365}y" if h > 8760 else f"{h // 24}d"
            except (TypeError, ValueError):
                hours_str = _esc(hours)
        rows += f"""
        <tr>
            <td><code>/dev/{_esc(s.get('dev'))}</code></td>
            <td style="color:{h_color}">{_esc(health)}</td>
            <td>{_esc(s.get('temp') or '?')}°C</td>
            <td>{hours_str}</td>
            <td style="color:{r_color}">{_esc(realloc)}</td>
        </tr>"""
    return rows


def raid_card_html(health):
    """Carte RAID : statut hérité, barre d'avancement, détail échappé."""
    status = legacy_raid(health)
    color = {"OK": "#4caf50", "DEGRADED": "#f44336", "MISSING": "#f44336",
             "SYNCING": "#ff9800"}.get(status, "#999")
    c = _fresh_check(health, "raid")
    detail = c.get("detail") if c else None
    pct = raid_progress(health)
    progress = ""
    if pct is not None:
        progress = f"""
            <div class="stat">
                <span class="label">Progress</span>
                <span>
                    <div class="bar" style="width:100px"><div class="fill" style="width:{pct:.1f}%;background:#ff9800"></div></div>
                    <span class="pct">{pct:.1f}%</span>
                </span>
            </div>"""
    return f"""
        <div class="card">
            <h2>RAID 5</h2>
            <div class="stat">
                <span class="label">Status</span>
                <span class="value" style="color:{color}">{status}</span>
            </div>
            {progress}
            <div class="detail"><code>{_esc(detail)}</code></div>
        </div>"""


def last_backup_html(health):
    return f'<div class="backup">Last backup: {_esc(legacy_last_backup(health))}</div>'


def render_page(health, now):
    hostname, ips = get_network()
    uptime = get_uptime()
    load1, load5, load15 = get_load()
    mem_total, mem_used, mem_pct = get_memory()
    temps = get_temperatures()
    fan = get_fan()
    disks = get_disks()
    smart = legacy_smart(health, SMART_DEVICES, now)
    services = get_services()
    date_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))

    # Temp colors helper
    def _temp_style(t, warn=45, crit=55):
        if t is None:
            return "#999", "?"
        color = "#4caf50" if t < warn else "#ff9800" if t < crit else "#f44336"
        return color, f"{t:.1f}"

    board_color, board_str = _temp_style(temps.get("board"), 40, 50)
    soc_color, soc_str = _temp_style(temps.get("soc"), 55, 70)

    # Fan display
    if fan and fan.get("rpm") is not None:
        fan_str = f'{fan["rpm"]} RPM'
        fan_color = "#4caf50" if fan["rpm"] > 0 else "#888"
    else:
        fan_str = "?"
        fan_color = "#999"

    # Memory bar color
    mem_color = "#4caf50" if mem_pct < 70 else "#ff9800" if mem_pct < 90 else "#f44336"

    # Disk rows
    disk_rows = ""
    for d in disks:
        pct = pct_to_int(d["pct"])
        bar_color = "#4caf50" if pct < 80 else "#ff9800" if pct < 95 else "#f44336"
        disk_rows += f"""
        <tr>
            <td><code>{html.escape(d['dev'])}</code></td>
            <td>{html.escape(d['mount'])}</td>
            <td>{html.escape(d['used'])} / {html.escape(d['size'])}</td>
            <td>
                <div class="bar"><div class="fill" style="width:{pct}%;background:{bar_color}"></div></div>
                <span class="pct">{d['pct']}</span>
            </td>
        </tr>"""

    smart_rows = smart_rows_html(smart)

    # Service rows
    svc_rows = ""
    for s in services:
        dot = '<span class="dot green"></span>' if s["running"] else '<span class="dot red"></span>'
        svc_rows += f'<div class="svc">{dot} {s["name"]}</div>'

    raid_html = raid_card_html(health)

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>{html.escape(hostname)} — NAS Dashboard</title>
<style>
* {{ margin:0; padding:0; box-sizing:border-box; }}
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
       background: #1a1a2e; color: #e0e0e0; padding: 20px; }}
h1 {{ color: #fff; margin-bottom: 20px; font-size: 1.5em; }}
h1 span {{ color: #888; font-weight: normal; font-size: 0.7em; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; }}
.card {{ background: #16213e; border-radius: 12px; padding: 20px; }}
.card h2 {{ color: #aaa; font-size: 0.85em; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 12px; }}
.stat {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }}
.label {{ color: #888; }}
.value {{ font-size: 1.3em; font-weight: bold; }}
.detail {{ margin-top: 8px; }}
.detail code {{ color: #888; font-size: 0.8em; word-break: break-all; }}
table {{ width: 100%; border-collapse: collapse; }}
th {{ text-align: left; padding: 4px 8px; color: #666; font-weight: normal; font-size: 0.8em; border-bottom: 1px solid #253558; }}
td {{ padding: 6px 8px; border-bottom: 1px solid #1a1a2e; font-size: 0.9em; }}
.bar {{ background: #1a1a2e; border-radius: 4px; height: 8px; flex: 1; display: inline-block; width: 60%; vertical-align: middle; }}
.fill {{ height: 100%; border-radius: 4px; transition: width 0.3s; }}
.pct {{ font-size: 0.85em; color: #aaa; margin-left: 8px; }}
.dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }}
.green {{ background: #4caf50; }}
.red {{ background: #f44336; }}
.orange {{ background: #ff9800; }}
.svc {{ display: inline-block; margin-right: 20px; margin-bottom: 4px; }}
.backup {{ color: #888; font-size: 0.85em; margin-top: 10px; }}
.footer {{ text-align: center; color: #555; margin-top: 20px; font-size: 0.8em; }}
.health {{ background: #16213e; border-radius: 12px; padding: 16px 20px; margin-bottom: 16px; border-left: 6px solid #999; }}
.health-head {{ font-size: 1.1em; font-weight: bold; }}
.health-why {{ color: #888; margin-top: 8px; }}
.health ul {{ list-style: none; margin-top: 10px; }}
.health li {{ margin-bottom: 4px; font-size: 0.9em; }}
.health code {{ color: #aaa; }}
.sev {{ display: inline-block; min-width: 5em; font-weight: bold; font-size: 0.85em; }}
.health-ok {{ border-left-color: #4caf50; }}
.health-warn {{ border-left-color: #ff9800; }}
.health-crit {{ border-left-color: #f44336; }}
.health-ok .health-status, .sev-ok .sev {{ color: #4caf50; }}
.health-warn .health-status, .sev-warn .sev {{ color: #ff9800; }}
.health-crit .health-status, .sev-crit .sev {{ color: #f44336; }}
.health-unknown .health-status, .sev-unknown .sev {{ color: #999; }}
</style>
</head>
<body>
<h1>{html.escape(hostname)} <span>{' / '.join(ips)}</span></h1>
{health_banner_html(health)}
<div class="grid">
    <div class="card">
        <h2>System</h2>
        <div class="stat">
            <span class="label">Uptime</span>
            <span class="value">{uptime}</span>
        </div>
        <div class="stat">
            <span class="label">Board Temp (LM75)</span>
            <span class="value" style="color:{board_color}">{board_str}&deg;C</span>
        </div>
        <div class="stat">
            <span class="label">SoC Temp</span>
            <span class="value" style="color:{soc_color}">{soc_str}&deg;C</span>
        </div>
        <div class="stat">
            <span class="label">Fan</span>
            <span class="value" style="color:{fan_color};font-size:1em">{fan_str}</span>
        </div>
        <div class="stat">
            <span class="label">Load</span>
            <span class="value" style="font-size:1em">{load1} / {load5} / {load15}</span>
        </div>
        <div class="stat">
            <span class="label">RAM</span>
            <span class="value" style="font-size:1em">{mem_used}M / {mem_total}M</span>
        </div>
        <div class="stat">
            <span class="label"></span>
            <span>
                <div class="bar" style="width:100px"><div class="fill" style="width:{mem_pct}%;background:{mem_color}"></div></div>
                <span class="pct">{mem_pct}%</span>
            </span>
        </div>
        <div class="stat">
            <span class="label">Date</span>
            <span class="value" style="font-size:0.9em">{date_str}</span>
        </div>
    </div>

    {raid_html}

    <div class="card">
        <h2>Storage</h2>
        <table>{disk_rows}</table>
    </div>

    <div class="card">
        <h2>Disk Health (SMART)</h2>
        <table>
            <tr><th>Disk</th><th>Health</th><th>Temp</th><th>Age</th><th>Realloc</th></tr>
            {smart_rows}
        </table>
    </div>

    <div class="card">
        <h2>Services</h2>
        <div style="margin-top:8px">{svc_rows}</div>
        {last_backup_html(health)}
    </div>
</div>
<div class="footer">DNS-345 &middot; Debian Bookworm &middot; Kernel {html.escape(run('uname -r'))} &middot; Auto-refresh 30s</div>
</body>
</html>"""
    return page


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            now = int(time.time())
            content = render_page(read_health(now), now).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", len(content))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == "/api/status":
            load1, load5, load15 = get_load()
            mem_total, mem_used, mem_pct = get_memory()
            live = {
                "uptime": get_uptime(),
                "temps": get_temperatures(),
                "fan": get_fan(),
                "load": [load1, load5, load15],
                "memory": {"total": mem_total, "used": mem_used, "pct": mem_pct},
                "services": get_services(),
            }
            now = int(time.time())
            data = json.dumps(api_payload(live, read_health(now), now))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data.encode())
        else:
            self.send_error(404)

    def log_message(self, format, *args):
        pass  # silent


def main():
    parser = argparse.ArgumentParser(description="DNS-345 NAS Web Dashboard")
    parser.add_argument("--port", type=int, default=PORT, help=f"Port (default: {PORT})")
    parser.add_argument("--bind", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    args = parser.parse_args()

    server = http.server.HTTPServer((args.bind, args.port), DashboardHandler)
    print(f"DNS-345 Dashboard: http://{args.bind}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
