#!/bin/sh
set -eu
test_source=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
test_build=$(mktemp -d /private/tmp/firm-station-helper.XXXXXX)
trap 'rm -rf "$test_build"' EXIT HUP INT TERM
mkdir -p "$test_build/module-cache"
# Every helper source, with TESTING dropping Main.swift's @main entry point.
xcrun swiftc -module-cache-path "$test_build/module-cache" -D TESTING \
  "$test_source/Main.swift" "$test_source/RequestFraming.swift" \
  "$test_source/PeerAuthentication.swift" "$test_source/UnixSocketListener.swift" \
  "$test_source/StationHelper.swift" "$test_source/StationRuntime.swift" \
  "$test_source/HandleStore.swift" "$test_source/LaunchReply.swift" \
  "$test_source/InspectionBudget.swift" "$test_source/Ledger.swift" \
  "$test_source/RequestValues.swift" "$test_source/HeldInput.swift" \
  "$test_source/LaunchPolicy.swift" "$test_source/ProcessIdentity.swift" \
  "$test_source/ExecutableCode.swift" \
  "$test_source/tests/StationHelperTests.swift" -o "$test_build/station-helper-tests"
"$test_build/station-helper-tests"
