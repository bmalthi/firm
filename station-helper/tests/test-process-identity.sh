#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_test process-identity-tests ProcessIdentity.swift tests/ProcessIdentityTests.swift
