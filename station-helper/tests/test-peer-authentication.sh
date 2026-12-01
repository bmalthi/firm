#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
for target in helper impostor nonhardened; do
  if [ "$target" = impostor ]; then set -- -D IMPOSTOR; else set --; fi
  suite_compile "$target" "$@" \
    PeerAuthentication.swift UnixSocketListener.swift HelperError.swift \
    tests/PeerAuthenticationTests.swift
done
codesign --force --options runtime --timestamp=none --sign - "$suite_build/helper"
codesign --force --options runtime --timestamp=none --sign - "$suite_build/impostor"
"$suite_build/helper" "$suite_build/impostor"
codesign --force --timestamp=none --sign - "$suite_build/nonhardened"
"$suite_build/nonhardened" "$suite_build/nonhardened" --expect-nonhardened
