#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
# Every helper source, with TESTING dropping Main.swift's @main entry point.
suite_test station-helper-tests -D TESTING \
  "$helper_source"/*.swift tests/StationHelperTests.swift
