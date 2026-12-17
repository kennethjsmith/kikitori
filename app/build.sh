#!/bin/zsh
# Build "Kikitori.app", install it to ~/Applications, and add it to the Dock (once).
# KIKITORI_APP_DIR=<folder>: build into that folder instead, for another Mac (no install, no Dock).
set -e
APPDIR="${0:A:h}"   # resolve before cd: a relative $0 would resolve against the new folder
PROJECT="${APPDIR:h}"
cd "$APPDIR"
OUT="build/Kikitori.app"
DEST="${KIKITORI_APP_DIR:-$HOME/Applications}/Kikitori.app"

rm -rf build && mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources"

# icon
[[ -f AppIcon.png ]] || (cd "$PROJECT" && uv run --with pillow python app/make_icon.py app/AppIcon.png)
ICONSET=build/AppIcon.iconset && mkdir -p $ICONSET
for s in 16 32 128 256 512; do
  sips -z $s $s AppIcon.png --out $ICONSET/icon_${s}x${s}.png >/dev/null
  sips -z $((s*2)) $((s*2)) AppIcon.png --out $ICONSET/icon_${s}x${s}@2x.png >/dev/null
done
iconutil -c icns $ICONSET -o "$OUT/Contents/Resources/AppIcon.icns"

swiftc -O main.swift -o "$OUT/Contents/MacOS/Kikitori" -framework Cocoa -framework WebKit

cat > "$OUT/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Kikitori</string>
  <key>CFBundleDisplayName</key><string>Kikitori</string>
  <key>CFBundleIdentifier</key><string>com.ken.studyplayer</string>
  <key>CFBundleExecutable</key><string>Kikitori</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.1</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSApplicationCategoryType</key><string>public.app-category.education</string>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
  <key>StudyProjectDir</key><string>$PROJECT</string>
</dict></plist>
EOF

codesign --force --sign - "$OUT" >/dev/null 2>&1 || true
mkdir -p "${DEST:h}"
rm -rf "$DEST" && cp -R "$OUT" "$DEST"
echo "installed: $DEST"
[[ -n ${KIKITORI_APP_DIR:-} ]] && exit 0

# Dock (only if it isn't there yet)
if ! defaults read com.apple.dock persistent-apps 2>/dev/null | grep -q "Kikitori.app"; then
  defaults write com.apple.dock persistent-apps -array-add "<dict><key>tile-data</key><dict><key>file-data</key><dict><key>_CFURLString</key><string>file://${DEST// /%20}/</string><key>_CFURLStringType</key><integer>15</integer></dict></dict></dict>"
  killall Dock
  echo "added to Dock"
fi
