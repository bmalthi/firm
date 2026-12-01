#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_test request-value-tests \
  RequestValues.swift HelperError.swift tests/RequestValuesTests.swift
