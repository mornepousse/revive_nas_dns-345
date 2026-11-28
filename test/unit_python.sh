#!/bin/sh
# Lanceur des tests Python (unittest) : tous les test/test_*.py.
#
# -B : aucun __pycache__ écrit dans le dépôt. TZ=UTC : dates déterministes.
# Pas de « -t . » : test/ n'est pas un paquet (pas de __init__.py) et unittest
# refuserait alors ce répertoire de départ ; test/ devient la racine d'import.
# La dernière ligne de sortie (OK, OK (skipped=N)) est celle qu'affiche la porte 6.
cd "$(dirname "$0")/.." || exit 1
TZ=UTC exec python3 -B -m unittest discover -s test -p 'test_*.py'
