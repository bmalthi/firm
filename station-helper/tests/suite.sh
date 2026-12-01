# Shared by the station-helper Swift suites. Each tests/test-<suite>.sh sources this
# file and calls suite_compile or suite_test with its own sources; tools/check.py runs
# the test-*.sh files, so this one is never run on its own.
helper_source=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
suite_name=$(basename -- "$0" .sh)
suite_name=${suite_name#test-}
# A short /private/tmp path keeps the suites' Unix socket paths under the 104-byte limit.
suite_build=$(mktemp -d "/private/tmp/firm-station-$suite_name.XXXXXX")
trap 'rm -rf "$suite_build"' EXIT
# A trapped signal would otherwise resume the suite after removing its build. Remove
# the build, then die of the same signal, so the suite fails as the signal meant.
suite_signalled() {
  rm -rf "$suite_build"
  trap - EXIT "$1"
  kill -s "$1" $$
}
for suite_signal in HUP INT TERM; do
  trap "suite_signalled $suite_signal" "$suite_signal"
done
mkdir -p "$suite_build/module-cache"

# suite_compile OUTPUT [SWIFTC-ARGUMENT | SOURCE]...
# Builds "$suite_build/OUTPUT". A relative .swift path names a file under station-helper/.
suite_compile() {
  suite_output=$1
  shift
  for suite_argument do
    case $suite_argument in
      /*|-*) ;;
      *.swift) suite_argument=$helper_source/$suite_argument ;;
    esac
    set -- "$@" "$suite_argument"
    shift
  done
  xcrun swiftc -module-cache-path "$suite_build/module-cache" "$@" \
    -o "$suite_build/$suite_output"
}

# suite_test OUTPUT [SWIFTC-ARGUMENT | SOURCE]...: compile, then run it without arguments.
suite_test() {
  suite_compile "$@"
  "$suite_build/$1"
}
