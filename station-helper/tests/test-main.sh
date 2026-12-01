#!/bin/sh
set -eu
test_source=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
test_build=$(mktemp -d /private/tmp/firm-station-main.XXXXXX)
trap 'rm -rf "$test_build"' EXIT HUP INT TERM
mkdir -p "$test_build/module-cache"
# TESTING drops Main.swift's @main entry point; a stand-in helper serves the protocol.
xcrun swiftc -module-cache-path "$test_build/module-cache" -D TESTING \
  "$test_source/Main.swift" "$test_source/RequestFraming.swift" \
  "$test_source/PeerAuthentication.swift" "$test_source/UnixSocketListener.swift" \
  "$test_source/RequestValues.swift" "$test_source/LaunchPolicy.swift" \
  "$test_source/tests/MainTests.swift" -o "$test_build/main-tests"
"$test_build/main-tests"
