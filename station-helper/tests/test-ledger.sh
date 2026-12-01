#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_test ledger-tests \
  Ledger.swift ProcessIdentity.swift HelperError.swift tests/LedgerTests.swift
