#!/usr/bin/env python3
"""Extract the _CPC package's NumEntries and Revision from a raw SSDT.

Minimal AML reader, only enough for a CPPC _CPC object: locate the "_CPC"
NameString, find the PackageOp that follows it (directly for Name, or behind a
ReturnOp for Method), decode PkgLength, then read the first two integer elements.
Prints every occurrence so inconsistent firmware is visible instead of hidden.
"""

import struct
import sys

PACKAGE_OP = 0x12


def pkg_length(buf, pos):
    first = buf[pos]
    follow = first >> 6
    if follow == 0:
        return first & 0x3F, 1
    value = first & 0x0F
    for i in range(follow):
        value |= buf[pos + 1 + i] << (4 + 8 * i)
    return value, 1 + follow


def read_int(buf, pos):
    """Read one AML integer object, returning (value, next_pos) or None."""
    op = buf[pos]
    if op == 0x00:
        return 0, pos + 1
    if op == 0x01:
        return 1, pos + 1
    if op == 0xFF:
        return 0xFFFFFFFFFFFFFFFF, pos + 1
    if op == 0x0A:
        return buf[pos + 1], pos + 2
    if op == 0x0B:
        return struct.unpack_from("<H", buf, pos + 1)[0], pos + 3
    if op == 0x0C:
        return struct.unpack_from("<I", buf, pos + 1)[0], pos + 5
    if op == 0x0E:  # QWordConst
        return struct.unpack_from("<Q", buf, pos + 1)[0], pos + 9
    return None


def find_cpc(buf):
    offset = 0
    while True:
        idx = buf.find(b"_CPC", offset)
        if idx < 0:
            return
        offset = idx + 4
        yield idx


def main(path):
    buf = open(path, "rb").read()
    seen = set()
    for idx in find_cpc(buf):
        # The PackageOp may follow the name directly (Name) or after a
        # ReturnOp (Method). Limit the search window so an unrelated package
        # much later in the table is never mistaken for _CPC's payload.
        window = buf[idx:idx + 64]
        rel = window.find(bytes([PACKAGE_OP]))
        if rel < 0:
            print(f"@{idx}: no package within 64 bytes, skipped")
            continue
        pos = idx + rel
        try:
            _, plen_bytes = pkg_length(buf, pos + 1)
        except IndexError:
            continue
        pos = pos + 1 + plen_bytes
        num_elements = buf[pos]
        pos += 1
        first = read_int(buf, pos)
        if not first:
            continue
        num_entries, pos = first
        second = read_int(buf, pos)
        if not second:
            continue
        revision, _ = second
        print(f"@{idx}: PackageNumElements={num_elements} "
              f"NumEntries={num_entries} Revision={revision}")
        seen.add((num_entries, revision, num_elements))
    if not seen:
        print("no _CPC package could be decoded")
    else:
        print("distinct (NumEntries, Revision, PackageNumElements):",
              sorted(seen))


if __name__ == "__main__":
    main(sys.argv[1])
