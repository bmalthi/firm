#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_test socket-tests \
  UnixSocketListener.swift Ledger.swift ProcessIdentity.swift HelperError.swift \
  tests/UnixSocketListenerTests.swift
