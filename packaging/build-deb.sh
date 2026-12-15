#!/bin/sh
# Build download-sorter_1.0.0_all.deb from the repository root.
# Usage: ./packaging/build-deb.sh
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Single source of truth: VERSION lives in src/download_sorter.py (the same
# constant the app footer and About dialog show), so the package version
# can never disagree with the app. Bump it there, rebuild, done.
VERSION="$(sed -n 's/^VERSION = "\([^"]*\)"/\1/p' "$ROOT/src/download_sorter.py" | head -n 1)"
if [ -z "$VERSION" ]; then
  echo "Could not read VERSION from src/download_sorter.py" >&2
  exit 1
fi
PACKAGE="download-sorter"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

chmod 755 "$STAGE"
mkdir -p "$STAGE/DEBIAN" \
         "$STAGE/usr/bin" \
         "$STAGE/usr/share/download-sorter" \
         "$STAGE/usr/share/applications" \
         "$STAGE/usr/share/icons/hicolor/scalable/apps" \
         "$STAGE/usr/share/doc/download-sorter"

cat > "$STAGE/DEBIAN/control" <<EOF
Package: $PACKAGE
Version: $VERSION
Architecture: all
Maintainer: froe
Depends: python3, python3-gi, gir1.2-gtk-4.0, librsvg2-common
Homepage: https://froesoftware.github.io/froe.github.io/
Section: utils
Priority: optional
Description: Sort your Downloads folder into Ubuntu's own folders
 Download Sorter scans a folder (Downloads by default), shows a preview of
 where every file will go, and sorts them into Pictures, Documents,
 Music, Videos, and Downloads subfolders for archives and installers.
 Folders that need creating trigger a warning first, and every sort
 can be undone.
EOF

cat > "$STAGE/usr/bin/download-sorter" <<'EOF'
#!/bin/sh
exec python3 /usr/share/download-sorter/download_sorter.py "$@"
EOF
chmod 755 "$STAGE/usr/bin/download-sorter"

install -m 644 "$ROOT/src/download_sorter.py" "$STAGE/usr/share/download-sorter/download_sorter.py"
install -m 644 "$ROOT/data/download-sorter.desktop" "$STAGE/usr/share/applications/download-sorter.desktop"
install -m 644 "$ROOT/data/download-sorter.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/download-sorter.svg"
install -m 644 "$ROOT/packaging/copyright" "$STAGE/usr/share/doc/download-sorter/copyright"

chmod 755 "$STAGE/DEBIAN"
find "$STAGE" -type d -exec chmod 755 {} +
dpkg-deb --root-owner-group --build "$STAGE" "$ROOT/${PACKAGE}_${VERSION}_all.deb"
cd "$ROOT"
sha256sum "${PACKAGE}_${VERSION}_all.deb" > SHA256SUMS
echo "Built $ROOT/${PACKAGE}_${VERSION}_all.deb"
cat SHA256SUMS
