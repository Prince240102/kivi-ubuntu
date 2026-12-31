#!/bin/bash
# Publishes the version in kivi/__init__.py as a GitHub release with the package attached.
# ./release.sh --dry-run does everything up to publishing.
set -euo pipefail
cd "$(dirname "$0")"

fail() { echo "$1" >&2; exit 1; }

version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' kivi/__init__.py)
tag=v$version
deb=dist/kivi-linux_${version}_all.deb
dry_run=${1:-}
[ -z "$dry_run" ] || [ "$dry_run" = --dry-run ] || fail "Usage: ./release.sh [--dry-run]"

[ -z "$(git status --porcelain)" ] || fail "Commit your changes first."
! git rev-parse -q --verify "refs/tags/$tag" >/dev/null ||
    fail "$tag exists already. Raise __version__ in kivi/__init__.py and commit it."
if [ -z "$dry_run" ]; then
    [ "$(git branch --show-current)" = main ] || fail "Switch to main first: releases are made from there."
    git remote get-url origin >/dev/null 2>&1 ||
        fail "There is no GitHub repository yet. Create one with: gh repo create NAME --private --source . --remote origin"
    gh auth status >/dev/null 2>&1 || fail "Sign in to GitHub first: gh auth login"
fi

echo "Testing…"
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
declare -A running
for file in tests/test_*.py; do
    name=$(basename "$file" .py)
    timeout 180 python3 -m unittest "tests.$name" >"$logs/$name" 2>&1 &
    running[$name]=$!
done
failed=
for name in "${!running[@]}"; do
    wait "${running[$name]}" || { failed=1; echo "--- $name"; cat "$logs/$name"; }
done
[ -z "$failed" ] || fail "Not released: tests failed."

packaging/build-deb.sh
if [ -n "$dry_run" ]; then
    echo "Ready to release $tag with $deb. Nothing was published."
    exit
fi

git tag -a "$tag" -m "Kivi for Ubuntu GNOME $version"
if ! git push --atomic origin main "$tag"; then
    git tag -d "$tag" >/dev/null
    fail "Not released: the push did not go through."
fi
gh release create "$tag" "$deb" --verify-tag --title "Kivi for Ubuntu GNOME $version" --generate-notes ||
    fail "$tag was pushed, but the release was not created. Try again with: gh release create $tag $deb --verify-tag --generate-notes"
