#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_compile executable-code-tests ExecutableCode.swift tests/ExecutableCodeTests.swift
codesign --force --timestamp=none --sign - "$suite_build/executable-code-tests"
cp "$suite_build/executable-code-tests" "$suite_build/other-code"
codesign --force --timestamp=none --sign - --identifier dev.firm.executable-code-other \
  "$suite_build/other-code"
"$suite_build/executable-code-tests" "$suite_build/other-code"
