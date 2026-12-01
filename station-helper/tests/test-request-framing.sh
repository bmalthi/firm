#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_test framing-tests RequestFraming.swift tests/RequestFramingTests.swift
