#!/usr/bin/env python3
"""Reader for BIGF archives (the .big files shipped with Generals and Zero Hour)."""

import struct
from pathlib import Path
from typing import Dict, Iterator, Tuple


class BigArchive:
    """Maps archive-internal paths to (offset, size) and reads entries on demand."""

    def __init__(self, path: Path):
        self.path = Path(path)
        with open(self.path, "rb") as f:
            header = f.read(16)
            if header[:4] not in (b"BIGF", b"BIG4"):
                raise ValueError(f"{self.path} is not a BIG archive")
            count = struct.unpack(">I", header[8:12])[0]
            table = f.read(header_table_size_hint(self.path, count))
        self.entries: Dict[str, Tuple[int, int]] = {}
        pos = 0
        for _ in range(count):
            offset, size = struct.unpack(">II", table[pos:pos + 8])
            pos += 8
            end = table.index(b"\0", pos)
            name = table[pos:end].decode("latin-1")
            pos = end + 1
            self.entries[name] = (offset, size)

    def names(self) -> Iterator[str]:
        return iter(self.entries)

    def find(self, suffix: str) -> str:
        """Return the single entry whose path ends with suffix (case-insensitive)."""
        wanted = suffix.replace("/", "\\").lower()
        matches = [n for n in self.entries if n.lower().endswith(wanted)]
        if len(matches) != 1:
            raise KeyError(f"{len(matches)} entries match '{suffix}' in {self.path.name}")
        return matches[0]

    def read(self, name: str) -> bytes:
        offset, size = self.entries[name]
        with open(self.path, "rb") as f:
            f.seek(offset)
            return f.read(size)


def header_table_size_hint(path: Path, count: int) -> int:
    """Upper bound for the directory size: entries are 8 bytes plus a path of at most 260 bytes."""
    return min(Path(path).stat().st_size - 16, count * (8 + 261))


def write_big(path: Path, files: Dict[str, bytes]) -> None:
    """Write a BIGF archive. Names are archive paths with backslashes, e.g. Data\\INI\\Object\\X.ini."""
    names = sorted(files)
    table_size = sum(8 + len(n.encode("latin-1")) + 1 for n in names)
    offset = 16 + table_size
    table = bytearray()
    blobs = bytearray()
    for name in names:
        data = files[name]
        table += struct.pack(">II", offset + len(blobs), len(data)) + name.encode("latin-1") + b"\0"
        blobs += data
    header = b"BIGF" + struct.pack("<I", 16 + table_size + len(blobs)) + struct.pack(">II", len(names), 16 + table_size)
    Path(path).write_bytes(header + table + blobs)
