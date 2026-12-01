#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
# TESTING drops Main.swift's @main entry point; a stand-in helper serves the protocol.
suite_test main-tests -D TESTING \
  Main.swift RequestFraming.swift PeerAuthentication.swift UnixSocketListener.swift \
  RequestValues.swift LaunchPolicy.swift HelperError.swift tests/MainTests.swift
