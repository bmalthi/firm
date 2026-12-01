#!/bin/sh
set -eu
# The workspace's pytest testpaths cover only the packages, so run these by path.
test_repository=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$test_repository"
uv run pytest -q -p no:cacheprovider -W error station-helper/tests/test_signing.py
