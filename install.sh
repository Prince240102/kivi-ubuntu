#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' kivi/__init__.py)
deb=./dist/kivi-linux_${version}_all.deb
packaging/build-deb.sh
sudo apt install --reinstall "$deb"
