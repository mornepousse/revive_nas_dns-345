"""Contrôle structurel de ha-monitoring.yaml (consommateur de /api/status).

legacy_smart (scripts/webui.py) sert `temp: ""` quand le relevé SMART est
périmé (disque en veille). Le filtre `int` de Home Assistant lève une erreur
sur "" sans défaut : erreur de gabarit toutes les 30 s dans le journal HA.
Chaque capteur de température SMART doit donc :
  - convertir avec un défaut (`int(none)`), pour que le gabarit ne lève jamais ;
  - porter un `availability` testé par `is_number`, pour passer à
    « indisponible » au lieu d'une erreur.

Lecture en texte, sans PyYAML ni jinja2 (dépôt en bibliothèque standard) :
le test vérifie la forme des gabarits, pas leur rendu.
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HA_FILE = os.path.join(ROOT, "ha-monitoring.yaml")

# `| int` suivi de `}}` ou d'un autre filtre : conversion sans défaut.
BARE_INT = re.compile(r"\|\s*int\s*(\}\}|\|)")


def sensor_blocks(text):
    """Découpe le fichier en blocs, un par entrée `- name:` de liste."""
    blocks, cur = [], None
    for line in text.splitlines():
        if re.match(r"^\s*- name:", line):
            cur = [line]
            blocks.append(cur)
        elif cur is not None:
            if re.match(r"^\s{0,4}\S", line):   # clé de niveau supérieur
                cur = None
            else:
                cur.append(line)
    return ["\n".join(b) for b in blocks]


def smart_temp_sensors(text):
    return [b for b in sensor_blocks(text)
            if "value_json.smart" in b and "attribute='temp'" in b]


def problems(block):
    """Liste des défauts d'un bloc de capteur de température SMART."""
    out = []
    vt = re.search(r"^\s*value_template:\s*(.*)$", block, re.M)
    if not vt:
        out.append("value_template absent")
    elif BARE_INT.search(vt.group(1)):
        out.append("int sans défaut dans value_template")
    av = re.search(r"^\s*availability:\s*(.*)$", block, re.M)
    if not av:
        out.append("availability absent")
    elif "is_number" not in av.group(1) or "attribute='temp'" not in av.group(1):
        out.append("availability ne teste pas temp par is_number")
    return out


GOOD = """\
      - name: "X sda Temperature"
        value_template: "{{ value_json.smart | selectattr('dev','eq','sda') | map(attribute='temp') | first | int(none) }}"
        availability: "{{ value_json.smart | selectattr('dev','eq','sda') | map(attribute='temp') | first | is_number }}"
        device_class: temperature
"""


class Helpers(unittest.TestCase):
    def test_good_block_has_no_problem(self):
        self.assertEqual(problems(smart_temp_sensors(GOOD)[0]), [])

    def test_bare_int_detected(self):
        bad = GOOD.replace("int(none)", "int")
        self.assertIn("int sans défaut dans value_template",
                      problems(smart_temp_sensors(bad)[0]))

    def test_missing_availability_detected(self):
        bad = "\n".join(l for l in GOOD.splitlines() if "availability" not in l)
        self.assertIn("availability absent", problems(smart_temp_sensors(bad)[0]))


class HaMonitoringFile(unittest.TestCase):
    def setUp(self):
        with open(HA_FILE, encoding="utf-8") as f:
            self.sensors = smart_temp_sensors(f.read())

    def test_four_disk_sensors_found(self):
        # Garde-fou : un découpage qui ne trouve rien rendrait le test creux.
        self.assertEqual(len(self.sensors), 4)

    def test_smart_temps_tolerate_empty_value(self):
        for block in self.sensors:
            name = block.splitlines()[0].strip()
            with self.subTest(sensor=name):
                self.assertEqual(problems(block), [])


if __name__ == "__main__":
    unittest.main()
