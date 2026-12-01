#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_test held-input-tests -parse-as-library HeldInput.swift tests/HeldInputTests.swift
