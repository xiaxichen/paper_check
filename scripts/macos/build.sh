#!/bin/zsh
# Build a workspace-local launcher for this Mac. No third-party build tools or downloads.
set -eu
umask 077
here=${0:A:h}
app=${here:h:h}/文档自查.app
flags=()
target=$(uname -m)
if (( $# )); then
  if [[ $# != 3 || $1 != --stage || $2 != /private/tmp/papercheck-release.*/文档自查.app || -e $2 || -L $2 ||
        ( $3 != arm64 && $3 != x86_64 ) ]]; then
    print -u2 "请使用 scripts/release/build.sh 生成独立版，或直接运行本脚本生成工作区版。"
    exit 2
  fi
  app=$2
  target=$3
  flags=(-D EMBEDDED_RUNTIME)
fi
scratch=$(mktemp -d /private/tmp/papercheck-build.XXXXXXXX)
trap '/bin/rm -rf -- "$scratch"' EXIT
cache="${TMPDIR:-/private/tmp}/papercheck-swift-cache-$UID-$target"
plutil -lint "$here/Info.plist"
xcrun swiftc -O -target "${target}-apple-macos13.0" -parse-as-library "${flags[@]}" \
  -module-cache-path "$cache" \
  "$here/Service.swift" "$here/ReviewPage.swift" "$here/Desktop.swift" -o "$scratch/Papercheck"
mkdir "$scratch/Papercheck.iconset"
xcrun swiftc -module-cache-path "$cache" "$here/Icon.swift" -o "$scratch/Icon"
"$scratch/Icon" "$scratch/Papercheck.iconset"
iconutil -c icns "$scratch/Papercheck.iconset" -o "$scratch/Papercheck.icns"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
install -m 600 "$here/Info.plist" "$app/Contents/Info.plist"
install -m 600 "$scratch/Papercheck.icns" "$app/Contents/Resources/Papercheck.icns"
install -m 700 "$scratch/Papercheck" "$app/Contents/MacOS/Papercheck"
if [[ -f "$here/../ocr/VisionOCR.swift" ]]; then
  if [[ "$target" == x86_64 && $# == 3 ]]; then
    # The Intel application's OCR helper alone also has a native arm64
    # slice for accurate Chinese Vision when this app runs under Rosetta.
    for cpu in x86_64 arm64; do
      xcrun swiftc -O -target "${cpu}-apple-macos13.0" -D UNIVERSAL_OCR -module-cache-path "$cache-$cpu" \
        "$here/../ocr/VisionOCR.swift" -o "$scratch/ocr-$cpu"
    done
    /usr/bin/lipo -create "$scratch/ocr-x86_64" "$scratch/ocr-arm64" -output "$scratch/PapercheckOCR"
  else
    xcrun swiftc -O -target "${target}-apple-macos13.0" -module-cache-path "$cache" \
      "$here/../ocr/VisionOCR.swift" -o "$scratch/PapercheckOCR"
  fi
  install -m 700 "$scratch/PapercheckOCR" "$app/Contents/MacOS/PapercheckOCR"
  codesign --force --sign - --timestamp=none "$app/Contents/MacOS/PapercheckOCR"
elif (( $# )); then
  print -u2 "独立版缺少 VisionOCR.swift"
  exit 1
fi
# The release builder adds its Python payload and signs the complete application.
if (( $# )); then exit 0; fi
# Local ad-hoc seal only. No developer identity, Keychain certificate or network access.
codesign --force --sign - --timestamp=none "$app"
codesign --verify --strict "$app"
print "已生成 $app"
