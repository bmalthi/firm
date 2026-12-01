"""The one decoder and emitter of untrusted JSON that host and guest share."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from firm_sandbox import guest_control, linux_vm, mac_vm, strict_json
from firm_sandbox.strict_json import (
    MAX_JSON_DEPTH,
    MAX_JSON_INTEGER_DIGITS,
    MAX_JSON_LINE_BYTES,
    flag,
    integer,
    json_object,
    json_objects,
    json_prefix,
    json_text,
    json_value,
    mapping,
    number,
    objects,
    text,
)


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


REFUSED_LINES = {
    "nan": '{"n":NaN}',
    "infinity": '{"n":Infinity}',
    "negative_infinity": '{"n":-Infinity}',
    "overflowing_float": '{"n":1e999}',
    "overflowing_negative_float": '{"n":-1e999}',
    "long_integer": '{"n":' + "9" * (MAX_JSON_INTEGER_DIGITS + 1) + "}",
    "too_deep": '{"n":' + _nested(MAX_JSON_DEPTH) + "}",
    "interpreter_deep": '{"n":' + _nested(200_000) + "}",
    "duplicate_key": '{"type":"error","type":"result"}',
    "array": "[1,2]",
    "string": '"x"',
    "truncated": '{"type":"result","result":"do',
    "bare_word": "not json",
    "blank": "   ",
    "byte_order_mark": '\ufeff{"n":1}',
}


@pytest.mark.parametrize("line", REFUSED_LINES.values(), ids=REFUSED_LINES)
def test_a_refused_line_is_skipped_and_only_value_error_reaches_a_document_reader(line):
    logs = "\n".join(['{"before":1}', line, '{"after":2}'])
    assert list(json_objects(logs)) == [(0, {"before": 1}), (2, {"after": 2})]
    assert list(json_objects(logs.encode())) == [(0, {"before": 1}), (2, {"after": 2})]
    assert json_object(line) is None
    assert json_object(bytearray(line.encode())) is None
    if line.lstrip("\ufeff").startswith("{"):
        for document in (line, line.encode(), bytearray(line.encode())):
            with pytest.raises(ValueError):
                json_value(document)


@pytest.mark.parametrize(
    "line", [line for line in REFUSED_LINES.values() if line.startswith("{")],
    ids=[name for name, line in REFUSED_LINES.items() if line.startswith("{")],
)
def test_a_value_inside_prose_follows_the_same_rules(line):
    with pytest.raises(ValueError):
        json_prefix("Answer: " + line + " and more", len("Answer: "))


def test_a_value_inside_prose_ends_where_it_ends():
    prose = 'Here: {"a": [1, {"b": 2}]} then {"c": 3}'
    value, end = json_prefix(prose, prose.index("{"))
    assert value == {"a": [1, {"b": 2}]} and prose[end:] == ' then {"c": 3}'
    with pytest.raises(ValueError):
        json_prefix('{"a":' * 3000, 0)  # Past the interpreter: was RecursionError.
    with pytest.raises(TypeError):
        json_prefix(b"{}", 0)


def test_a_document_is_bytes_or_text():
    assert json_value(bytearray(b'{"a":[1]}')) == {"a": [1]}
    with pytest.raises(TypeError):
        json_value(None)


def test_the_limits_themselves_are_accepted():
    widest = '{"n":' + "9" * MAX_JSON_INTEGER_DIGITS + "}"
    deepest = '{"n":' + _nested(MAX_JSON_DEPTH - 1) + "}"
    assert json_object(widest) == {"n": int("9" * MAX_JSON_INTEGER_DIGITS)}
    assert json_object(deepest) is not None
    assert json_object('{"n":1e308,"m":-0.0}') == {"n": 1e308, "m": -0.0}


def test_line_length_is_bounded_and_only_newline_separates_lines():
    padding = MAX_JSON_LINE_BYTES - len('{"s":""}')
    assert json_object('{"s":"' + "x" * padding + '"}') is not None
    assert json_object('{"s":"' + "x" * (padding + 1) + '"}') is None
    separators = '{"s":"a\u2028b\u2029c\u0085d"}\r'
    assert list(json_objects(separators + "\n")) == [(0, {"s": "a\u2028b\u2029c\u0085d"})]


def test_invalid_utf8_is_replaced_and_lone_surrogates_are_not_text():
    ((_, event),) = json_objects(b'{"s":"a\xffb","t":"\\ud800"}\n')
    assert event["s"] == "a\ufffdb"
    assert text(event, "s") == "a\ufffdb"
    assert text(event, "t") is None


def test_json_objects_takes_only_bytes_or_str():
    with pytest.raises(TypeError):
        list(json_objects(None))


ACCESSOR_VALUES = [
    None, True, False, 0, 1, -1, 2**70, 1.5, 1e308, 10**400, "", "x", "\ud800",
    [], {}, [{}], {"a": 1}, ["x", {"b": 2}],
]
BOUND = 2**50


@pytest.mark.parametrize("value", ACCESSOR_VALUES, ids=repr)
def test_accessors_return_only_their_own_type_or_none(value):
    for container in ({"k": value}, [value], value, None):
        assert text(container, "k") is None or text(container, "k") == value == str(value)
        found = integer(container, "k", BOUND)
        assert found is None or (type(found) is int and 0 <= found <= BOUND)
        found = number(container, "k")
        assert found is None or (type(found) is float and math.isfinite(found))
        assert flag(container, "k") is None or flag(container, "k") is value
        assert mapping(container, "k") is None or mapping(container, "k") is value
        assert all(type(item) is dict for item in objects(container, "k"))
    assert integer({"k": True}, "k", 5) is None and number({"k": True}, "k") is None
    assert integer({"k": 6}, "k", 5) is None and integer({"k": 5}, "k", 5) == 5


def test_the_emitter_writes_compact_json_and_never_nan_or_infinity():
    assert json_text({"a": [1, 2.5], "b": "\u2028"}) == '{"a":[1,2.5],"b":"\\u2028"}'
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            json_text({"n": bad})


REFUSE_FIRM = '''import importlib.abc, json, runpy, sys
class RefuseFirm(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] in ("firm_runtime", "firm_sandbox", "strict_json"):
            raise AssertionError("imported " + fullname)
sys.meta_path.insert(0, RefuseFirm())
'''
STANDALONE = REFUSE_FIRM + '''module = runpy.run_path(sys.argv[1])
try:
    module["json_value"]("[" * 100000)
except ValueError:
    print(json.dumps(module["json_value"]('{"a":[1]}')))
'''


def test_the_decoder_runs_by_path_without_either_package(tmp_path):
    # Inside the role VM it is staged as a lone file and loaded by path.
    staged = tmp_path / "strict-json"
    staged.write_bytes(Path(strict_json.__file__).read_bytes())
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", STANDALONE, str(staged)],
        capture_output=True, text=True, cwd=tmp_path, check=True, timeout=20,
    )
    assert json.loads(result.stdout) == {"a": [1]}


# The installed controller run as the guest runs it: by path, the decoder its own sibling.
INSTALLED = REFUSE_FIRM + '''controller = runpy.run_path(sys.argv[1])
decoder = controller["strict_json"]
assert decoder.__file__ == sys.argv[2], decoder.__file__
try:
    decoder.json_value("[" * 100000)
except ValueError:
    print(json.dumps(decoder.json_value('{"a":[1]}')))
'''


@pytest.mark.parametrize("driver,source", [
    (linux_vm, "linux_vm_guest.py"), (mac_vm, "mac_vm_guest.py"),
])
def test_each_installed_controller_loads_the_decoder_beside_it_by_path(tmp_path, driver, source):
    controller = Path(driver.__file__).with_name(source)
    files = guest_control.controller_files(controller, driver.CONTROLLER)
    # One source file, installed root-owned beside the controller: no copy of the decoder.
    assert files == {
        driver.CONTROLLER: controller.read_bytes(),
        "/usr/local/libexec/strict_json.py": Path(strict_json.__file__).read_bytes(),
    }
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    for path, content in files.items():
        (libexec / Path(path).name).write_bytes(content)
    # Where a lookup on sys.path could find a module a role planted, there is one.
    (tmp_path / "strict_json.py").write_text("raise SystemExit('the planted decoder ran')\n")
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", INSTALLED,
         str(libexec / Path(driver.CONTROLLER).name), str(libexec / "strict_json.py")],
        capture_output=True, text=True, cwd=tmp_path, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"a": [1]}
