"""Porte 8 : aucun secret dans les fichiers suivis par git.

Le dépôt est public. Signale : URL de webhook (Discord, Slack), clé privée,
jeton Bearer, affectation d'un mot de passe / jeton / secret littéral, IPv4 publique.
IPv4 RFC 1918 et spéciales tolérées, ainsi qu'une liste blanche explicite de
résolveurs DNS publics (connus de tous, ne révèlent rien).

Usage : python3 -B test/secret_scan.py   (code 1 s'il trouve quelque chose)
"""

import ipaddress
import os
import re
import subprocess
import sys

ALLOWED_PUBLIC_IPV4 = {"8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1", "9.9.9.9"}

PATTERNS = [
    ("webhook", re.compile(r"https?://(?:[\w-]+\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\S+")),
    ("webhook", re.compile(r"hooks\.slack\.com/services/\S+")),
    ("clé privée", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("jeton Bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
]
# Nom de secret, éventuellement préfixé (GITHUB_TOKEN, DB_PASSWORD, MQTT_PASS),
# suivi d'une valeur littérale. Une valeur qui commence par $, < ou { est une
# référence ou un gabarit ; une valeur contenant ( ou [ est calculée
# (os.environ[...], getpass.getpass(), read_secret(path)) : ni l'une ni l'autre
# n'est un secret écrit dans le fichier.
ASSIGNMENT = re.compile(
    r"(?i)(?:\b|_)(?:password|passwd|passe|pass|mot_de_passe|token|secret|api_?key)\b"
    r"[\"']?\s*[:=]\s*[\"']?(?![$<{])(?P<value>[^\s\"']{8,})")
# Bornée : pas de chiffre ni de point juste avant, pas de « .chiffre » ni de
# chiffre juste après — un OID SNMP (1.3.6.1.4.1.2021.10) n'est pas une IPv4,
# mais une adresse publique en fin de phrase, suivie d'un point, en reste une.
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")


def scan_text(path: str, text: str) -> list[str]:
    found = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for name, rx in PATTERNS:
            if rx.search(line):
                found.append(f"{path}:{lineno}: {name}")
        if any(not set("([") & set(m.group("value")) for m in ASSIGNMENT.finditer(line)):
            found.append(f"{path}:{lineno}: affectation de secret")
        for m in IPV4.finditer(line):
            ip = m.group(0)
            try:
                public = ipaddress.ip_address(ip).is_global
            except ValueError:
                continue
            if public and ip not in ALLOWED_PUBLIC_IPV4:
                found.append(f"{path}:{lineno}: IPv4 publique {ip}")
    return found


def main() -> int:
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    files = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True,
                           capture_output=True).stdout.split(b"\0")
    found = []
    for name in filter(None, files):
        path = os.path.join(root, os.fsdecode(name))
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as f:
            data = f.read()
        if b"\0" in data:
            continue
        found += scan_text(os.fsdecode(name), data.decode("utf-8", errors="replace"))
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
