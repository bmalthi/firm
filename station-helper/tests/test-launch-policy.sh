#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_compile launch-policy-tests \
  LaunchPolicy.swift HelperError.swift tests/LaunchPolicyTests.swift
# A locally built app: an ad-hoc signed bundle, like a role's build on the drive.
local_app="$suite_build/Local Build.app"
mkdir -p "$local_app/Contents/MacOS"
cp "$suite_build/launch-policy-tests" "$local_app/Contents/MacOS/LocalBuild"
printf '%s' '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>CFBundleIdentifier</key><string>dev.firm.local-build</string><key>CFBundleExecutable</key><string>LocalBuild</string><key>CFBundlePackageType</key><string>APPL</string></dict></plist>' > "$local_app/Contents/Info.plist"
codesign --force --timestamp=none --sign - "$local_app"
"$suite_build/launch-policy-tests" "$local_app"
