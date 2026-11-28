"""Tests de test/secret_scan.py (porte 8).

Les échantillons positifs sont assemblés par concaténation à l'exécution :
écrits d'un bloc, ils feraient rougir la porte sur ce fichier même.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from secret_scan import scan_text  # noqa: E402


class SecretScan(unittest.TestCase):
    def test_discord_webhook(self):
        self.assertTrue(scan_text("f", "url=https://discord.com/api/" + "webhooks/123/abc"))

    def test_slack_webhook(self):
        self.assertTrue(scan_text("f", "https://hooks.slack" + ".com/services/T0/B0/x"))

    def test_private_key(self):
        self.assertTrue(scan_text("f", "-----BEGIN " + "OPENSSH PRIVATE KEY-----"))

    def test_password_assignment(self):
        self.assertTrue(scan_text("f", "pass" + "word = 'hunter22xyz'"))

    def test_token_assignment(self):
        self.assertTrue(scan_text("f", "TOK" + "EN=abcdef0123456789"))

    def test_public_ipv4(self):
        self.assertTrue(scan_text("f", "SRC=user@93.184." + "216.34"))

    def test_finding_format(self):
        found = scan_text("dir/f.txt", "ok\nSRC=93.184." + "216.34\n")
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].startswith("dir/f.txt:2: "), found[0])

    # I3 : noms préfixés et PASS seul
    def test_prefixed_token(self):
        self.assertTrue(scan_text("f", "GITHUB_TOK" + "EN=abcdef0123456789"))

    def test_prefixed_password(self):
        self.assertTrue(scan_text("f", "DB_PASS" + "WORD=hunter22xyzab"))

    def test_prefixed_pass(self):
        self.assertTrue(scan_text("f", "MQTT_PA" + "SS=hunter22xyzab"))

    def test_bare_pass(self):
        self.assertTrue(scan_text("f", "PA" + "SS=hunter22xyzab"))

    # M3 : webhook Discord versionné, en-tête Bearer
    def test_discord_versioned_webhook(self):
        self.assertTrue(scan_text("f", "https://discord.com/api/v10/" + "webhooks/123/abc"))

    def test_bearer_header(self):
        self.assertTrue(scan_text("f", "Authorization: Bear" + "er abcdefghijklmnop0123"))

    # M1 : un OID SNMP n'est pas une IPv4
    def test_snmp_oid_ok(self):
        self.assertEqual(scan_text("f", "snmpget 1.3.6.1.4.1.2021.10"), [])

    def test_public_ipv4_end_of_sentence(self):
        self.assertTrue(scan_text("f", "Copie vers 93.184." + "216.34."))

    # M2 : valeur calculée (appel, indexation), pas un littéral
    def test_env_lookup_ok(self):
        self.assertEqual(scan_text("f", 'token = os.environ["HA_TOKEN"]'), [])

    def test_getpass_ok(self):
        self.assertEqual(scan_text("f", "password = getpass.getpass()"), [])

    def test_function_call_ok(self):
        self.assertEqual(scan_text("f", "secret = read_secret(path)"), [])

    def test_private_ipv4_ok(self):
        self.assertEqual(scan_text("f", "192.168.1.27 10.0.0.1 172.16.0.1"), [])

    def test_special_ipv4_ok(self):
        self.assertEqual(scan_text("f", "0.0.0.0 127.0.0.1 255.255.255.255"), [])

    def test_allowlisted_resolver(self):
        self.assertEqual(scan_text("f", "nameserver 8.8.8.8"), [])

    def test_variable_reference_ok(self):
        self.assertEqual(scan_text("f", 'PASSWORD="$PASS_FILE"'), [])

    def test_placeholder_ok(self):
        self.assertEqual(scan_text("f", "token: <TOKEN>"), [])

    def test_version_string_ok(self):
        self.assertEqual(scan_text("f", "U-Boot 1.1.4 Marvell 3.5.9"), [])

    def test_invalid_address_ignored(self):
        self.assertEqual(scan_text("f", "999.300.1.2"), [])


if __name__ == "__main__":
    unittest.main()
