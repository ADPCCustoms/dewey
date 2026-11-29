#!/usr/bin/env bash
# Build Dewey on macOS or Linux (the Windows build is build.bat).
# Needs Python 3 with Tk: on Linux, sudo apt install python3-tk python3-venv
set -e
cd "$(dirname "$0")"
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt pyinstaller
if [ "$(uname)" = "Darwin" ]; then
  pyinstaller --noconfirm --windowed --name Dewey --icon icon.icns --add-data "icon.png:." image_library.py
  codesign --force --deep --sign - dist/Dewey.app || true
  echo "Done: dist/Dewey.app"
else
  pyinstaller --noconfirm --onefile --name Dewey --add-data "icon.png:." image_library.py
  echo "Done: dist/Dewey"
fi
