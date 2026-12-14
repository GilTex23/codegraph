#!/bin/sh
set -eu
exec "${PYTHON:-python3}" -I -X utf8 "$(dirname "$0")/installer.py" --uninstall
