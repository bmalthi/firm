"""The host's unpacking of the Linux guest's export stream: its contract, a hostile-stream
fuzz, and the real guest walker's own output unpacked end to end.

The names are chosen for this host's volume (APFS, case-insensitive and
normalization-insensitive): it is the volume, not a model of it, that the unpacker asks.
"""

import errno
import io
import os
import random
import stat
import tarfile

import pytest

from firm_sandbox import export_unpack
from firm_sandbox import linux_vm_guest as guest

TREES = ("drive", "homes")
# A case pair newer than Python's Unicode tables, which the volume folds together.
TJE, TJE_SMALL = chr(0x1C89), chr(0x1C8A)
UNASSIGNED, NONCHARACTER = chr(0x0378), chr(0xFFFF)  # valid UTF-8 the volume refuses
COMPOSED, DECOMPOSED = "Caf" + chr(0xE9), "cafe" + chr(0x301)


def regular(name, data=b"work", *, mode=0o644, mtime=1_000_000):
    member = tarfile.TarInfo(name)
    member.size, member.mode, member.mtime = len(data), mode, mtime
    return member, data


def directory(name, *, mtime=1_000_000):
    member = tarfile.TarInfo(name)
    member.type, member.mode, member.mtime = tarfile.DIRTYPE, 0o755, mtime
    return member, None


def link(name, target, kind=tarfile.SYMTYPE):
    member = tarfile.TarInfo(name)
    member.type, member.linkname = kind, target
    return member, None


def special(name, kind):
    member = tarfile.TarInfo(name)
    member.type = kind
    return member, None


def archive(*members):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w|") as stream:
        for member, payload in members:
            stream.addfile(member, None if payload is None else io.BytesIO(payload))
    return data.getvalue()


def unpack(root, *members, trees=TREES):
    return export_unpack.unpack(io.BytesIO(archive(*members)), root, trees)


def names(refused):
    return [entry["name"] for entry in refused]


def test_unpacks_files_directories_and_links_with_their_modes_and_times(tmp_path):
    refused = unpack(
        tmp_path,
        directory("drive", mtime=3_000_000),
        directory("drive/org", mtime=2_000_000),
        regular("drive/org/run.sh", b"#!/bin/sh\n", mode=0o4777, mtime=1_500_000),
        regular("drive/org/notes.md", b"notes", mode=0o466),
        link("drive/org/latest", "notes.md"),
        link("drive/up", ".."),
        regular("homes/r-a/work/draft.md", b"draft"),
    )
    assert refused == []
    org = tmp_path / "drive" / "org"
    assert stat.S_IMODE((org / "run.sh").stat().st_mode) == 0o755
    assert stat.S_IMODE((org / "notes.md").stat().st_mode) == 0o644
    assert (org / "run.sh").stat().st_mtime == 1_500_000
    assert os.readlink(org / "latest") == "notes.md"
    # Applied once the members under them were in.
    assert (tmp_path / "drive").stat().st_mtime == 3_000_000
    assert org.stat().st_mtime == 2_000_000
    # Parents the guest does not archive are made.
    assert (tmp_path / "homes" / "r-a" / "work" / "draft.md").read_bytes() == b"draft"


def test_refuses_links_that_may_point_outside_the_export(tmp_path):
    refused = unpack(
        tmp_path,
        link("drive/escape", "/etc/passwd"),
        link("drive/org/up", "../../.."),
        link("drive/org/around", "a/../../.."),
        link("drive/org/empty", ""),
        link("drive/org/top", "../.."),
        link("drive/org/records", "../../events.jsonl"),
        link("drive/org/sibling", "../other/./file"),
    )
    assert [(entry["name"], entry["reason"]) for entry in refused] == [
        (name, "link may point outside the export")
        for name in ("drive/escape", "drive/org/up", "drive/org/around", "drive/org/empty")
    ]
    assert sorted(os.listdir(tmp_path / "drive" / "org")) == ["records", "sibling", "top"]


def test_refuses_a_later_member_the_volume_takes_as_the_same(tmp_path):
    refused = unpack(
        tmp_path,
        regular("homes/r/work/Makefile", b"first"),
        regular("homes/r/work/makefile", b"second"),
        regular(f"homes/r/work/{COMPOSED}", b"composed"),
        regular(f"homes/r/work/{DECOMPOSED}", b"decomposed"),
    )
    assert refused == [
        {"name": name, "reason": "the host volume already holds this name"}
        for name in ("homes/r/work/makefile", f"homes/r/work/{DECOMPOSED}")
    ]
    work = tmp_path / "homes" / "r" / "work"
    assert sorted(os.listdir(work)) == sorted(["Makefile", COMPOSED])
    assert (work / "Makefile").read_bytes() == b"first"


@pytest.mark.parametrize("first", ["link", "file"])
def test_refuses_what_lies_under_a_link_or_file_the_volume_takes_as_the_same(tmp_path, first):
    earlier = (
        link("homes/a/work/Foo", "../../..") if first == "link"
        else regular("homes/a/work/Foo", b"x")
    )
    refused = unpack(
        tmp_path,
        earlier,
        directory("homes/a/work/foo"),
        regular("homes/a/work/foo/events.jsonl", b"planted"),
    )
    assert refused == [
        {"name": "homes/a/work/foo", "reason": "the host volume already holds this name"},
        {"name": "homes/a/work/foo/events.jsonl", "reason": "under a link or a file"},
    ]
    assert os.listdir(tmp_path) == ["homes"]
    assert os.listdir(tmp_path / "homes" / "a" / "work") == ["Foo"]


def test_a_later_directory_the_volume_takes_as_the_same_holds_its_members_in_the_earlier(
    tmp_path,
):
    refused = unpack(
        tmp_path,
        directory("drive/Docs"),
        directory("drive/Docs/sub", mtime=1_000_000),
        regular("drive/Docs/a.md", b"a"),
        directory("drive/docs"),
        regular("drive/docs/b.md", b"b"),
        regular("drive/docs/A.md", b"planted"),
        regular("drive/docs/sub", b"planted"),
    )
    assert names(refused) == ["drive/docs", "drive/docs/A.md", "drive/docs/sub"]
    docs = tmp_path / "drive" / "Docs"
    assert os.listdir(tmp_path / "drive") == ["Docs"]
    assert sorted(os.listdir(docs)) == ["a.md", "b.md", "sub"]
    assert (docs / "a.md").read_bytes() == b"a"
    assert (docs / "sub").stat().st_mtime == 1_000_000


def test_unpacks_only_the_guest_trees_and_never_through_an_earlier_member(tmp_path):
    refused = unpack(
        tmp_path,
        link("drive/up", ".."),
        link("drive/records", "../events.jsonl"),
        regular("drive/notes.md"),
        regular("firm.sqlite3-wal", b"planted"),
        regular("homes/a/work/notes.md", b"planted"),
        regular("drive/up/firm.sqlite3-wal", b"planted"),
        regular("drive/./org/events.jsonl", b"planted"),
        regular("drive//org/events.jsonl", b"planted"),
        regular("/drive/org/events.jsonl", b"planted"),
        regular("drive/records", b"planted"),
        regular("drive/notes.md/inside", b"planted"),
        regular("drive", b"planted"),
        trees=("drive",),
    )
    assert [(entry["name"], entry["reason"]) for entry in refused] == [
        ("firm.sqlite3-wal", "outside the exported trees"),
        ("homes/a/work/notes.md", "outside the exported trees"),
        ("drive/up/firm.sqlite3-wal", "under a link or a file"),
        ("drive/./org/events.jsonl", "not a plain relative name"),
        ("drive//org/events.jsonl", "not a plain relative name"),
        ("/drive/org/events.jsonl", "not a plain relative name"),
        ("drive/records", "the host volume already holds this name"),
        ("drive/notes.md/inside", "under a link or a file"),
        ("drive", "a tree's root must be a directory"),
    ]
    assert os.listdir(tmp_path) == ["drive"]
    assert sorted(os.listdir(tmp_path / "drive")) == ["notes.md", "records", "up"]
    assert (tmp_path / "drive" / "notes.md").read_text() == "work"


def test_keeps_a_directory_named_like_a_refused_link(tmp_path):
    refused = unpack(
        tmp_path,
        link("drive/shared/BAD", "/etc/passwd"),
        directory("drive/shared/bad"),
        regular("drive/shared/bad/report.md"),
    )
    assert names(refused) == ["drive/shared/BAD"]
    assert (tmp_path / "drive" / "shared" / "bad" / "report.md").read_text() == "work"


def test_refuses_names_the_host_volume_cannot_store_and_keeps_the_rest(tmp_path):
    deep = "drive/" + "/".join(["d" * 200] * 6)
    not_utf8 = os.fsdecode(b"drive/bad-\xff.txt")
    refused = unpack(
        tmp_path,
        regular("drive/before.md"),
        regular(not_utf8),
        regular(f"drive/x{UNASSIGNED}y.md"),
        directory(f"drive/dir{UNASSIGNED}"),
        regular(f"drive/dir{UNASSIGNED}/inside.md"),
        link(f"drive/link{NONCHARACTER}", "before.md"),
        regular("drive/" + "a" * 256),
        regular(deep),
        regular("drive/after.md"),
    )
    assert refused == [
        {"name": "drive/bad-\\xff.txt", "reason": "Illegal byte sequence"},
        {"name": f"drive/x{UNASSIGNED}y.md", "reason": "Illegal byte sequence"},
        {"name": f"drive/dir{UNASSIGNED}", "reason": "Illegal byte sequence"},
        {"name": f"drive/dir{UNASSIGNED}/inside.md", "reason": "Illegal byte sequence"},
        {"name": f"drive/link{NONCHARACTER}", "reason": "Illegal byte sequence"},
        {"name": "drive/" + "a" * 256, "reason": "File name too long"},
        {"name": deep, "reason": "path too long for the host to open"},
    ]
    assert sorted(os.listdir(tmp_path / "drive")) == ["after.md", "before.md"]


def test_refuses_a_directory_nested_deeper_than_the_guest_walks(tmp_path):
    depth = guest.EXPORT_MAX_DEPTH
    refused = unpack(
        tmp_path, *(directory("/".join(["drive"] + ["d"] * level)) for level in range(depth + 1))
    )
    assert refused == [{
        "name": "/".join(["drive"] + ["d"] * depth),
        "reason": "nested deeper than the export walks",
    }]


def test_refuses_hard_links_and_special_files(tmp_path):
    refused = unpack(
        tmp_path,
        regular("drive/kept.md"),
        link("drive/hard", "drive/kept.md", tarfile.LNKTYPE),
        link("drive/missing", "drive/nowhere", tarfile.LNKTYPE),
        special("drive/pipe", tarfile.FIFOTYPE),
        special("drive/null", tarfile.CHRTYPE),
        special("drive/disk", tarfile.BLKTYPE),
        regular("drive/after.md"),
    )
    assert refused == [
        {"name": name, "reason": "not a file, directory or link"}
        for name in ("drive/hard", "drive/missing", "drive/pipe", "drive/null", "drive/disk")
    ]
    assert sorted(os.listdir(tmp_path / "drive")) == ["after.md", "kept.md"]


def test_a_newer_unicode_case_pair_cannot_steer_members_out_of_the_tree(tmp_path):
    # A link under one name must not carry members sent under the other.
    refused = unpack(
        tmp_path,
        directory("drive"),
        link(f"drive/{TJE}", ".."),
        directory(f"drive/{TJE_SMALL}"),
        regular(f"drive/{TJE_SMALL}/events.jsonl", b"planted"),
        regular(f"drive/{TJE_SMALL}/inputs/x", b"planted"),
        regular("drive/kept.md"),
    )
    assert names(refused) == [
        f"drive/{TJE_SMALL}", f"drive/{TJE_SMALL}/events.jsonl", f"drive/{TJE_SMALL}/inputs/x",
    ]
    assert os.listdir(tmp_path) == ["drive"]
    assert sorted(os.listdir(tmp_path / "drive")) == ["kept.md", TJE]


@pytest.mark.parametrize("code", sorted(export_unpack.FATAL), ids=errno.errorcode.get)
def test_a_volume_that_cannot_go_on_stops_the_export(tmp_path, monkeypatch, code):
    real_open = os.open

    def failing(name, *args, **kwargs):
        if name == "second.md":
            raise OSError(code, os.strerror(code))
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(export_unpack.os, "open", failing)
    with pytest.raises(export_unpack.VolumeFailed, match="Export stopped at drive/second.md"):
        unpack(tmp_path, regular("drive/first.md"), regular("drive/second.md"))


@pytest.mark.parametrize("code", [errno.EACCES, errno.EFBIG, errno.EINVAL], ids=errno.errorcode.get)
def test_any_other_error_refuses_only_that_member_and_leaves_no_part_of_it(
    tmp_path, monkeypatch, code
):
    real_fchmod = os.fchmod

    def failing(fd, mode):
        if os.fstat(fd).st_size == len(b"second"):
            raise OSError(code, os.strerror(code))
        return real_fchmod(fd, mode)

    monkeypatch.setattr(export_unpack.os, "fchmod", failing)
    refused = unpack(
        tmp_path, regular("drive/first.md"), regular("drive/second.md", b"second"),
        regular("drive/third.md"),
    )
    assert refused == [{"name": "drive/second.md", "reason": os.strerror(code)}]
    assert sorted(os.listdir(tmp_path / "drive")) == ["first.md", "third.md"]


# Empty, inside the first header, inside the first file, inside the second file. (A cut
# at a later header reads as the archive's end: the guest's exit status catches that.)
@pytest.mark.parametrize("cut", [0, 100, 512 + 2, 512 + 4096 + 512 + 2])
def test_a_stream_tarfile_cannot_read_is_broken(tmp_path, cut):
    data = archive(regular("drive/a.md", b"x" * 4000), regular("drive/b.md"))
    with pytest.raises(export_unpack.StreamBroken):
        export_unpack.unpack(io.BytesIO(data[:cut]), tmp_path, TREES)


def pax_archive(*members):
    """A pax archive of ``(name, pax headers)`` regular members."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT) as out:
        for name, headers in members:
            member, payload = regular(name)
            member.pax_headers = headers
            out.addfile(member, io.BytesIO(payload))
    return stream.getvalue()


# GNU sparse headers in each of the three pax encodings, malformed as a bad guest
# controller could write them. tarfile parses them while reading the header.
MALFORMED_SPARSE = {
    "0.0-offset": {"GNU.sparse.offset": "x", "GNU.sparse.numbytes": "1"},
    "0.0-numbytes": {"GNU.sparse.offset": "0", "GNU.sparse.numbytes": "x"},
    "0.1-map": {"GNU.sparse.map": "0,x"},
    "0.1-map-empty": {"GNU.sparse.map": ""},
    "1.0-map": {"GNU.sparse.major": "1", "GNU.sparse.minor": "0",
                "GNU.sparse.realsize": "4"},
    "1.0-version": {"GNU.sparse.major": "x", "GNU.sparse.minor": "0"},
    "size": {"GNU.sparse.size": "x", "GNU.sparse.map": "0,4"},
}


@pytest.mark.parametrize("headers", MALFORMED_SPARSE.values(), ids=MALFORMED_SPARSE)
@pytest.mark.parametrize("first", [True, False])
def test_a_header_tarfile_cannot_parse_is_a_broken_stream(tmp_path, headers, first):
    ahead = [] if first else [("drive/a.md", {})]
    data = pax_archive(*ahead, ("drive/sparse.md", headers))
    try:
        refused = export_unpack.unpack(io.BytesIO(data), tmp_path, TREES)
    except export_unpack.StreamBroken:
        return
    # A header tarfile does read is a member: a sparse one refused, a plain one written.
    written = tmp_path / "drive" / "sparse.md"
    if refused:
        assert refused == [{"name": "drive/sparse.md", "reason": "a sparse file"}]
        assert not written.exists()
    else:
        assert written.read_bytes() == b"work"


@pytest.mark.parametrize("at", [0, 512, 4096])
def test_what_the_callers_stream_raises_passes_unchanged(tmp_path, at):
    class Stopping(io.BytesIO):
        def read(self, size=-1):
            if self.tell() >= at:
                raise RuntimeError("the caller stopped the export")
            return super().read(size)

    data = archive(regular("drive/a.md", b"x" * 4000), regular("drive/b.md"))
    with pytest.raises(RuntimeError, match="the caller stopped") as raised:
        export_unpack.unpack(Stopping(data), tmp_path, TREES)
    assert type(raised.value) is RuntimeError


def test_a_sparse_member_is_refused_however_large_it_claims_to_be(tmp_path):
    headers = {"GNU.sparse.map": "0,4", "GNU.sparse.realsize": str(2**60),
               "GNU.sparse.size": str(2**60)}
    refused = export_unpack.unpack(
        io.BytesIO(pax_archive(("drive/huge.md", headers), ("drive/b.md", {}))),
        tmp_path, TREES,
    )
    assert refused == [{"name": "drive/huge.md", "reason": "a sparse file"}]
    assert sorted(os.listdir(tmp_path / "drive")) == ["b.md"]


class Served:
    """A stream of ``parts``: bytes as they are, an int as that many zero bytes made as
    they are read and never held. ``served`` counts what was read."""

    def __init__(self, *parts):
        self.parts, self.served = list(parts), 0

    def read(self, size=-1):
        while self.parts and not self.parts[0]:
            self.parts.pop(0)
        if not self.parts:
            return b""
        part = self.parts[0]
        length = len(part) if isinstance(part, bytes) else part
        take = length if size < 0 else min(size, length)
        if isinstance(part, bytes):
            data, self.parts[0] = part[:take], part[take:]
        else:
            data, self.parts[0] = bytes(take), part - take
        self.served += take
        return data


def raw_header(name, size, kind):
    member = tarfile.TarInfo(name)
    member.size, member.type = size, kind
    return member.tobuf(format=tarfile.USTAR_FORMAT)


EXTENDED = {
    "pax": (tarfile.XHDTYPE, "././@PaxHeader"),
    "long-name": (tarfile.GNUTYPE_LONGNAME, "././@LongLink"),
    "long-link": (tarfile.GNUTYPE_LONGLINK, "././@LongLink"),
}
# What comes before the extended header: nothing, a file the unpacker writes, and a
# directory claiming a size, which has no data in the stream and must not widen the bound.
AHEAD = {
    "nothing": b"",
    "file": raw_header("drive/a.md", 4000, tarfile.REGTYPE) + b"x" * 4096,
    "claimed-directory": raw_header("drive", 2**32, tarfile.DIRTYPE),
}


@pytest.mark.parametrize("kind", EXTENDED.values(), ids=EXTENDED)
@pytest.mark.parametrize("ahead", AHEAD.values(), ids=AHEAD)
def test_an_extended_header_of_any_claimed_size_is_broken_within_a_bounded_read(
    tmp_path, kind, ahead
):
    """tarfile holds an extended header whole while it parses it; the guest names its
    size. The read stops one allowance past where the header began."""
    claimed = 64 * 1024 * 1024
    stream = Served(ahead, raw_header(kind[1], claimed, kind[0]), claimed,
                    raw_header("drive", 0, tarfile.DIRTYPE), bytes(1024))
    with pytest.raises(export_unpack.StreamBroken, match="larger than any"):
        export_unpack.unpack(stream, tmp_path, TREES)
    # The allowance, the record tarfile had read ahead and the one that crossed it.
    bound = len(ahead) + export_unpack.HEADER_ALLOWANCE + 2 * tarfile.RECORDSIZE
    assert stream.served <= bound < claimed


@pytest.mark.parametrize("name", ["drive/large.bin", "outside.bin"], ids=["written", "skipped"])
def test_the_rest_of_a_large_member_is_not_counted_against_the_next_header(tmp_path, name):
    large = b"x" * (3 * export_unpack.HEADER_ALLOWANCE)
    refused = unpack(tmp_path, directory("drive"), regular(name, large), regular("drive/b.md"))
    assert names(refused) == ([] if name.startswith("drive/") else [name])
    assert (tmp_path / "drive" / "b.md").read_bytes() == b"work"


def test_reads_the_stream_to_its_end(tmp_path):
    data = io.BytesIO(archive(regular("drive/a.md")) + b"\0" * 20000)
    export_unpack.unpack(data, tmp_path, TREES)
    assert data.read() == b""


# ---- hostile streams -------------------------------------------------------------------

FUZZ_SEED, FUZZ_STREAMS = 20261122, 300
# Names this volume folds together, names it refuses, and names a host record has.
NAMES = ["a", "A", TJE, TJE_SMALL, COMPOSED, DECOMPOSED, "x" + UNASSIGNED,
         os.fsdecode(b"f\xff"), "events.jsonl", "inputs"]
FOLDS = {"a": "A", "A": "a", TJE: TJE_SMALL, TJE_SMALL: TJE,
         COMPOSED: DECOMPOSED, DECOMPOSED: COMPOSED}
KINDS = [tarfile.REGTYPE] * 4 + [tarfile.DIRTYPE] * 3 + [tarfile.SYMTYPE] * 4 + [
    tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE, tarfile.CONTTYPE, tarfile.GNUTYPE_SPARSE,
]


SPARSE_HEADERS = [
    *MALFORMED_SPARSE.values(),
    {"GNU.sparse.map": "0,4,100,4", "GNU.sparse.realsize": "1000000"},
    {"GNU.sparse.map": "0,4", "GNU.sparse.realsize": "x"},
    {"GNU.sparse.map": "-1,4"},
    {"GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.realsize": "1000000",
     "GNU.sparse.name": "drive/renamed"},
    {"GNU.sparse.major": "0", "GNU.sparse.minor": "1", "GNU.sparse.map": "0"},
]


def hostile_members(rng):
    """A stream's members, built on each other: later names go under earlier ones or a
    name the volume takes as the same, and links aim at earlier links and climb past them."""
    members, seen, links = [], [], []
    for _ in range(rng.randrange(1, 30)):
        kind = rng.choice(KINDS)
        chained = kind == tarfile.SYMTYPE and links and rng.random() < 0.5
        if chained:  # beside an earlier link, climbing through it
            earlier = rng.choice(links)
            parts = earlier[:-1] + [rng.choice(NAMES)]
        elif seen and rng.random() < 0.7:
            parts = [FOLDS.get(part, part) if rng.random() < 0.3 else part
                     for part in rng.choice(seen)]
            parts += [rng.choice(NAMES) for _ in range(rng.randrange(3))]
        else:
            parts = [rng.choice(["drive"] * 6 + ["homes"] * 2 + ["firm.sqlite3", "", "."])]
            parts += [rng.choice(NAMES) for _ in range(rng.randrange(4))]
        if rng.random() < 0.05:
            parts.insert(rng.randrange(len(parts) + 1), rng.choice(["", ".", ".."]))
        seen.append(parts)
        member = tarfile.TarInfo(("/" if rng.random() < 0.03 else "") + "/".join(parts))
        member.type = kind
        member.mode = rng.randrange(0o10000)
        member.mtime = rng.choice([0, 1_000_000, 2**33, rng.randrange(2**31)])
        payload = None
        if chained:
            target = [earlier[-1]] + [".."] * rng.randrange(1, len(parts) + 2)
            member.linkname = "/".join(target)
        elif kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            target = [".."] * rng.randrange(len(parts) + 1)
            for _ in range(rng.randrange(4)):
                target.append(rng.choice([*NAMES[:6], *rng.choice(seen), "..", "..", "."]))
            member.linkname = ("/" if rng.random() < 0.05 else "") + "/".join(target)
        elif kind in (tarfile.REGTYPE, tarfile.CONTTYPE):
            payload = rng.randbytes(rng.randrange(2000))
            member.size = len(payload)
            if rng.random() < 0.15:  # GNU sparse headers, well formed or not
                member.pax_headers = dict(rng.choice(SPARSE_HEADERS))
        if kind == tarfile.SYMTYPE:
            links.append(parts)
        members.append((member, payload))
    return members


def inside(path, root):
    return os.path.commonpath([os.path.realpath(path), root]) == root


def test_hostile_streams_never_write_outside_or_through_a_link(tmp_path):
    rng = random.Random(FUZZ_SEED)
    for attempt in range(FUZZ_STREAMS):
        outer = tmp_path / str(attempt)
        root = outer / "guest"
        root.mkdir(parents=True)
        (outer / "events.jsonl").write_text("host")
        data = bytearray(archive(*hostile_members(rng)))
        mutated = rng.random() < 0.2  # a frame the guest controller would never write
        for _ in range(rng.randrange(1, 8) if mutated else 0):
            data[rng.randrange(len(data))] = rng.randrange(256)
        try:
            refused = export_unpack.unpack(io.BytesIO(bytes(data)), root, TREES)
        except export_unpack.StreamBroken:
            refused = None
        assert sorted(os.listdir(outer)) == ["events.jsonl", "guest"]
        assert (outer / "events.jsonl").read_text() == "host"
        assert set(os.listdir(root)) <= set(TREES)
        real_root = os.path.realpath(root)
        for current, directories, files in os.walk(root):
            for entry in directories + files:
                path = os.path.join(current, entry)
                mode = os.lstat(path).st_mode
                assert stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISLNK(mode)
                if stat.S_ISLNK(mode):
                    assert inside(path, real_root), (attempt, path, os.readlink(path))
        if refused is None:
            continue
        assert all(set(entry) == {"name", "reason"} and entry["reason"] for entry in refused)
        if mutated:
            continue  # the members it read are not the ones written
        # Every member, under the name tarfile reads back, is either listed or on disk below
        # real directories only.
        listed = {entry["name"] for entry in refused}
        with tarfile.open(fileobj=io.BytesIO(bytes(data)), mode="r|") as stream:
            for member in stream:
                if os.fsencode(member.name).decode(errors="backslashreplace") in listed:
                    continue
                parts = member.name.split("/")
                for depth in range(1, len(parts)):
                    ancestor = root.joinpath(*parts[:depth])
                    assert stat.S_ISDIR(os.lstat(ancestor).st_mode), (attempt, member.name)
                assert os.path.lexists(root / member.name), (attempt, member.name)


# ---- the guest walker's own stream -----------------------------------------------------


def test_the_guest_walkers_stream_unpacks_to_the_tree_it_walked(tmp_path, monkeypatch):
    source = tmp_path / "srv"
    work = source / "org" / "founder" / "work"
    work.mkdir(parents=True)
    (work / "notes.md").write_text("drive")
    (work / "notes.md").chmod(0o640)
    (work / "run.sh").write_text("#!/bin/sh\n")
    (work / "run.sh").chmod(0o755)
    (work / "latest").symlink_to("notes.md")
    (work / "outside").symlink_to("/etc")
    (source / "org" / "up").symlink_to("../../..")
    (source / "org" / "shared").symlink_to("../org/founder")
    os.mkfifo(work / "pipe")
    (source / "empty").mkdir()
    os.utime(source / "empty", (1_000_000, 1_000_000))
    home = tmp_path / "home" / "firmrole-r-a"
    (home / "work").mkdir(parents=True)
    (home / "work" / "draft.md").write_text("private")
    (home / "work" / "draft.md").chmod(0o600)
    (home / ".cache").mkdir()
    sessions_root = tmp_path / "sessions"
    (sessions_root / "r-a" / "sessions").mkdir(parents=True)
    (sessions_root / "r-a" / "sessions" / "s.jsonl").write_text("{}\n")
    (sessions_root / "r-a" / "sessions" / "s.jsonl").chmod(0o644)
    monkeypatch.setattr(guest, "SESSIONS", sessions_root)
    monkeypatch.setattr(guest, "database", lambda: {"roles": {"r-a": {"home": str(home)}}})
    stream = io.BytesIO()
    guest.export({"operation": "export", "root": str(source), "homes": True}, stream)
    stream.seek(0)
    destination = tmp_path / "unpacked"
    destination.mkdir()
    refused = export_unpack.unpack(stream, destination, TREES)
    assert refused == [
        {"name": "drive/org/founder/work/outside", "reason": "link may point outside the export"},
        {"name": "drive/org/up", "reason": "link may point outside the export"},
    ]

    def tree(top, drop=()):
        listing = {}
        for current, directories, files in os.walk(top):
            for entry in directories + files:
                path = os.path.join(current, entry)
                relative = os.path.relpath(path, top)
                info = os.lstat(path)
                if relative in drop or stat.S_ISFIFO(info.st_mode):
                    continue
                if stat.S_ISLNK(info.st_mode):
                    listing[relative] = ("link", os.readlink(path))
                elif stat.S_ISDIR(info.st_mode):
                    listing[relative] = ("directory", int(info.st_mtime))
                else:
                    with open(path, "rb") as opened:
                        listing[relative] = ("file", stat.S_IMODE(info.st_mode), opened.read())
        return listing

    assert tree(destination / "drive") == tree(
        source, drop={"org/founder/work/outside", "org/up"}
    )
    assert tree(destination / "homes" / "r-a" / "work") == tree(home / "work")
    assert tree(destination / "homes" / "r-a" / "sessions") == tree(sessions_root / "r-a")
