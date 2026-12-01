#!/bin/sh
set -eu
test_source=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
test_build=$(mktemp -d /private/tmp/firm-station-build.XXXXXX)
trap 'rm -rf "$test_build"' EXIT HUP INT TERM

refused() {
  if env FIRM_HELPER_SIGN_IDENTITY=- FIRM_HELPER_SIGN_KEYCHAIN= "$@" \
    sh "$test_source/build.sh" "$test_build/refused" "$control" "$station" 2>/dev/null; then
    echo "build.sh accepted control $control, station $station, $*" >&2
    exit 1
  fi
  test ! -e "$test_build/refused"
}

# Arguments the helper would reject at launch are refused before anything is built.
for pair in '501 501' '505 502' '502 502' '509 502' '0 502' '501 0' '501 0502' \
  'x 502' '501 -1' '' '501 4294967289' '99999999999 502'; do
  set -- $pair
  control=${1:-}
  station=${2:-}
  refused FIRM_HELPER_BUILD_VERSION=1
done
control=501
station=502
# An empty version takes the default, 1.
for version in '.1' '1.' '1..2' '1.2.3.4' 'a' '1-2'; do
  refused FIRM_HELPER_BUILD_VERSION="$version"
done
if env FIRM_HELPER_SIGN_IDENTITY= sh "$test_source/build.sh" "$test_build/refused" 501 502 \
  2>/dev/null; then
  echo 'build.sh built without a signing identity' >&2
  exit 1
fi

# A disposable build is a hardened, ad hoc signed bundle carrying its station accounts.
app=$(env FIRM_HELPER_SIGN_IDENTITY=- FIRM_HELPER_SIGN_KEYCHAIN= FIRM_HELPER_BUILD_VERSION=1.2.3 \
  sh "$test_source/build.sh" "$test_build/helper" 501 510 2>/dev/null)
test "$app" = "$test_build/helper/Firm Station Helper.app"
plist="$app/Contents/Info.plist"
test "$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$plist")" = dev.firm.station-helper
test "$(/usr/libexec/PlistBuddy -c 'Print CFBundleVersion' "$plist")" = 1.2.3
test "$(/usr/libexec/PlistBuddy -c 'Print FirmStationControlUID' "$plist")" = 501
test "$(/usr/libexec/PlistBuddy -c 'Print FirmStationFirstUID' "$plist")" = 510
test "$(/usr/libexec/PlistBuddy -c 'Print FirmStationEnvironment' "$plist")" = vm-session
codesign --verify --strict "$app"
codesign --display --verbose=1 "$app" 2>&1 | grep -q 'flags=.*runtime'
# Outside a VM, or without a configured station UID, the helper refuses to serve.
if "$app/Contents/MacOS/FirmStationHelper" --socket "$test_build/station.sock" >/dev/null; then
  echo 'the helper served outside its configured station' >&2
  exit 1
fi
echo 'Build tests passed'
