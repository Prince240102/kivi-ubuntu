#!/bin/bash
# Builds dist/kivi-linux_<version>_all.deb.
set -euo pipefail
cd "$(dirname "$0")/.."

version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' kivi/__init__.py)
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
chmod 755 "$root"

put() { install -D -m "$1" -t "$root/$2" "${@:3}"; }
put 644 usr/share/kivi-linux/kivi kivi/*.py kivi/*.css
put 755 usr/bin packaging/kivi-linux
put 644 usr/share/applications packaging/io.github.kivi_linux.Kivi.desktop
put 644 usr/share/metainfo packaging/io.github.kivi_linux.Kivi.metainfo.xml
put 644 usr/share/icons/hicolor/scalable/apps packaging/icons/hicolor/scalable/apps/*.svg
put 644 usr/share/icons/hicolor/symbolic/apps packaging/icons/hicolor/symbolic/apps/*.svg
put 644 usr/lib/udev/rules.d packaging/60-kivi.rules
put 644 usr/lib/modules-load.d packaging/kivi-linux.conf
put 644 usr/share/doc/kivi-linux README.md
size=$(du -sk --apparent-size "$root" | cut -f1)
put 755 DEBIAN packaging/debian/postinst packaging/debian/postrm
sed "s/@VERSION@/$version/; s/@SIZE@/$size/" packaging/debian/control > "$root/DEBIAN/control"
chmod 644 "$root/DEBIAN/control"

mkdir -p dist
dpkg-deb --root-owner-group --build "$root" "dist/kivi-linux_${version}_all.deb"
